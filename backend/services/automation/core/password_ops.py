"""Google 账号修改密码自动化核心逻辑（DrissionPage 浏览器执行）。

流程：
1. 访问 https://myaccount.google.com/signinoptions/password?hl=en
2. 若未登录或会话失效，自动复用 login_with_detail 完成登录
3. 自动处理 "Verify it's you" 重验证（Google Authenticator TOTP / 当前密码 / 选择验证方式 / 切换其他方式）
4. 在 Password 页面精准定位并填写 New password / Confirm new password，点击 Change password
5. 处理可能的“部分设备将退出登录”二次确认弹窗
6. 严格核实修改成功信号；仅在确认成功时返回 success=True（由调用方落库新密码与刷新 Cookies）
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any

from core.parsing import with_google_hl
from services.account_abandoned import ABANDONED_STOP_MESSAGE
from services.auth_steps import (
    click_try_another_way,
    enter_password,
    enter_totp,
    is_selection_challenge_url,
    is_switchable_challenge_url,
    is_totp_input_page,
    select_authenticator_option,
    selection_without_authenticator,
)
from services.automation.types import (
    AutomationResult,
    CancelledError,
    ErrorCode,
    StepTracker,
    check_active_cancel,
    sleep_active_cancel,
)
from services.browser import (
    _click_login_skip,
    _email_identity_candidates,
    _has_password_input,
    _is_accounts_google_url,
    _is_myaccount_google_url,
    _is_myaccount_interstitial_url,
    _page_text_snapshot,
    _sanitize_url_for_display,
    _url_host_path,
    diagnose_google_login_state,
    login_with_detail,
)
from services.page_wait import (
    safe_click,
    safe_ele,
    safe_input,
    safe_navigate,
    wait_page_stable,
)
from services.password_generator import validate_new_password
from services.recaptcha_solver import solve_recaptcha_if_enabled

logger = logging.getLogger(__name__)

GOOGLE_PASSWORD_CHANGE_URL = "https://myaccount.google.com/signinoptions/password"

_LOGIN_ERROR_CODE_MAP: dict[str, ErrorCode] = {
    "captcha_required": ErrorCode.CAPTCHA_REQUIRED,
    "manual_verification_required": ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    "invalid_credentials": ErrorCode.INVALID_CREDENTIALS,
    "login_rejected": ErrorCode.LOGIN_REJECTED,
    "account_abandoned": ErrorCode.ACCOUNT_ABANDONED,
}

# 改密按钮多语言文本（全小写比对）
_SUBMIT_BUTTON_LABELS = (
    "change password",
    "更改密码",
    "變更密碼",
    "修改密码",
    "パスワードを変更",
    "비밀번호 변경",
    "changer le mot de passe",
    "modifier le mot de passe",
    "cambiar contraseña",
    "alterar senha",
    "passwort ändern",
    "đổi mật khẩu",
    "thay đổi mật khẩu",
    "сменить пароль",
    "изменить пароль",
    "şifreyi değiştir",
    "ubah sandi",
    "เปลี่ยนรหัสผ่าน",
)

# 二次确认弹窗内的确认按钮文案（不含取消）
_CONFIRM_DIALOG_LABELS = (
    *_SUBMIT_BUTTON_LABELS,
    "continue",
    "confirm",
    "ok",
    "确定",
    "確認",
    "继续",
    "繼續",
    "続行",
    "확인",
    "tiếp tục",
)

_CANCEL_DIALOG_LABELS = (
    "cancel",
    "close",
    "learn more",
    "取消",
    "关闭",
    "關閉",
    "了解详情",
    "キャンセル",
    "취소",
    "hủy",
)

# 改密成功文案特征（多语言）
_PASSWORD_CHANGED_SUCCESS_MARKERS = (
    "password changed successfully",
    "your password was changed",
    "password updated",
    "your password has been changed",
    "密码已更改",
    "密码已更新",
    "已更改密码",
    "已成功更改密码",
    "密碼已變更",
    "パスワードを変更しました",
    "비밀번호가 변경되었습니다",
    "đã thay đổi mật khẩu",
    "mot de passe modifié",
    "contraseña cambiada",
    "passwort geändert",
    "senha alterada",
    "пароль изменен",
    "пароль изменён",
)

# 改密失败明确文案映射（关键字 -> 中文清晰提示）
_PASSWORD_ERROR_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        (
            "used before",
            "previously used",
            "haven't already used",
            "haven’t already used",
            "之前使用过",
            "已使用过",
            "最近使用过",
            "請勿重複使用",
            "请勿重复使用",
            "以前に使用した",
            "이전에 사용한",
        ),
        "Google 拒绝修改：该密码近期已使用过，请换一个新密码",
    ),
    (
        (
            "stronger password",
            "too weak",
            "too easy to guess",
            "mix of letters, numbers",
            "密码强度不够",
            "更强的密码",
            "过于简单",
            "安全性更高",
            "もっと強力なパスワード",
            "더 안전한 비밀번호",
        ),
        "Google 拒绝修改：新密码强度不足，请增加密码位数或重新随机生成",
    ),
    (
        (
            "use 8 characters or more",
            "at least 8 characters",
            "至少包含 8 个字符",
            "至少 8 个字符",
            "8 文字以上",
            "8자 이상",
        ),
        "Google 拒绝修改：新密码长度不足 8 位",
    ),
    (
        (
            "didn't match",
            "didn’t match",
            "don't match",
            "don’t match",
            "两次输入的密码不一致",
            "密码不匹配",
            "パスワードが一致しません",
            "비밀번호가 일치하지",
        ),
        "两次输入的新密码不一致，请重试",
    ),
    (
        (
            "something went wrong",
            "can't change your password",
            "can’t change your password",
            "couldn't change your password",
            "couldn’t change your password",
            "try again later",
            "出了点问题",
            "无法更改密码",
            "请稍后重试",
        ),
        "Google 返回改密异常，请稍后重试或通过远程桌面 (noVNC) 查看详情",
    ),
)

def _is_authenticator_totp_page(page, url_l: str, text_l: str) -> bool:
    """识别 Google Authenticator 验证码页（避免被 "get a verification code" 误判为短信验证）。"""
    if is_switchable_challenge_url(url_l) or is_selection_challenge_url(url_l):
        return False
    if any(m in url_l for m in ("challenge/pwd", "challenge/recaptcha", "challenge/captcha")):
        return False
    if "challenge/totp" in url_l:
        return True
    if is_totp_input_page(page, url_l):
        return True
    return ("authenticator" in text_l or "验证器" in text_l or "驗證器" in text_l) and bool(
        safe_ele(page, 'css:input[type="tel"]:not(#phoneNumberId)', timeout=0.2, retries=1)
    )


def _sleep_cancellable(seconds: float, cancel_token=None, *, step: float = 0.4) -> None:
    sleep_active_cancel(max(0.0, seconds), cancel_token)


def _is_on_password_change_url(url: str) -> bool:
    host, path = _url_host_path(url)
    return host == "myaccount.google.com" and "/signinoptions/password" in path


def _is_on_myaccount_non_password_url(url: str) -> bool:
    if not _is_myaccount_google_url(url):
        return False
    if _is_myaccount_interstitial_url(url):
        return False
    _, path = _url_host_path(url)
    return not any(
        m in path
        for m in ("signinoptions/password", "/intro", "/account/about", "servicelogin", "signin")
    )


def _is_resumable_login_page(page, url: str, html: str, text: str, email: str) -> bool:
    """判断浏览器是否正停在登录/验证中途页，切勿在改密入口导航冲掉刚通过的人机验证。"""
    url_l = (url or "").casefold()
    if not url_l or "sessionexpired" in url_l:
        return False
    _, current_path = _url_host_path(url_l)
    if (
        _is_myaccount_interstitial_url(url_l)
        and current_path != "/intro"
        and not current_path.startswith("/intro/")
    ):
        return True
    if not _is_accounts_google_url(url_l):
        return False
    if "speedbump/" in current_path or "confirmidentifier" in current_path:
        return True
    if any(
        marker in current_path
        for marker in (
            "challenge/pwd",
            "challenge/totp",
            "challenge/recaptcha",
            "challenge/captcha",
        )
    ):
        return True
    if is_selection_challenge_url(url_l) or is_switchable_challenge_url(url_l):
        return True
    html_l = (html or "").casefold()
    text_l = (text or "").casefold()
    candidates = _email_identity_candidates(email)
    has_identity = any(c in html_l or c in text_l for c in candidates)
    return bool(has_identity and _has_password_input(page))


def _is_cold_login_page(url: str, html: str, text: str, email: str) -> bool:
    """判断是否需要走完整账号登录流程（而不是已登录态的 Verify it's you 重验证）。"""
    url_l = (url or "").casefold()
    html_l = (html or "").casefold()
    text_l = (text or "").casefold()

    host, path = _url_host_path(url_l)
    if (host == "myaccount.google.com" and (
        path == "/intro" or path.startswith("/intro/") or "account/about" in path
    )):
        return True

    if host != "accounts.google.com":
        return False

    # accountchooser / identifier / ServiceLogin 且没有 challenge 时属于冷登录
    if any(m in path for m in ("/identifier", "accountchooser", "servicelogin")):
        if "/challenge/" not in path and "confirmidentifier" not in path:
            return True

    # 如果页面出现邮箱输入框，且不在 challenge 页，属于冷登录
    if 'id="identifierid"' in html_l and "/challenge/" not in path:
        return True

    # 如果页面在 accounts.google.com 但既不含目标邮箱也看不到 Verify it's you
    candidates = _email_identity_candidates(email)
    has_identity = any(c in html_l or c in text_l for c in candidates)
    return not has_identity and "/challenge/" not in path


def _inspect_password_form(page) -> dict[str, Any]:
    """使用 JS 检测页面上可见的改密输入框并打上临时角色标记，避开 Wiz SPA 隐藏旧节点。"""
    if not hasattr(page, "run_js"):
        return {"ready": False, "count": 0, "roles": []}

    js = r"""
    return (() => {
      const inputs = Array.from(document.querySelectorAll('input'));
      for (const el of inputs) {
        el.removeAttribute('data-accops-pw');
      }
      const isVisible = (el) => {
        if (!el || el.disabled || el.readOnly) return false;
        if (el.closest('[aria-hidden="true"]')) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
          return false;
        }
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10;
      };
      const candidates = inputs.filter((el) => {
        const t = (el.type || '').toLowerCase();
        const name = (el.name || '').toLowerCase();
        const ac = (el.autocomplete || '').toLowerCase();
        if (!isVisible(el)) return false;
        if (t === 'password') return true;
        if (t === 'text' && (name === 'password' || name === 'confirmation_password' || ac === 'new-password')) {
          return true;
        }
        return false;
      });

      const describe = (el) => {
        const labelParts = [
          el.name || '',
          el.id || '',
          el.autocomplete || '',
          el.getAttribute('aria-label') || '',
          el.placeholder || '',
        ];
        return labelParts.join(' ').toLowerCase();
      };

      let currentEl = null;
      let newEl = null;
      let confirmEl = null;

      for (const el of candidates) {
        const desc = describe(el);
        const name = (el.name || '').toLowerCase();
        const ac = (el.autocomplete || '').toLowerCase();
        if (!confirmEl && (
          name === 'confirmation_password' ||
          name === 'confirm_password' ||
          desc.includes('confirm') ||
          desc.includes('确认') ||
          desc.includes('確認') ||
          desc.includes('re-enter') ||
          desc.includes('again')
        )) {
          confirmEl = el;
        } else if (!currentEl && (
          ac === 'current-password' ||
          desc.includes('current password') ||
          desc.includes('old password') ||
          desc.includes('当前密码') ||
          desc.includes('旧密码')
        )) {
          currentEl = el;
        } else if (!newEl && (
          name === 'password' ||
          name === 'new_password' ||
          ac === 'new-password' ||
          desc.includes('new password') ||
          desc.includes('新密码') ||
          desc.includes('新密碼')
        )) {
          newEl = el;
        }
      }

      // 兜底：按 DOM 顺序识别 2 框 (新密码 + 确认新密码) 或 3 框 (当前 + 新 + 确认)
      if ((!newEl || !confirmEl) && candidates.length === 2) {
        newEl = candidates[0];
        confirmEl = candidates[1];
      } else if ((!newEl || !confirmEl) && candidates.length === 3) {
        currentEl = currentEl || candidates[0];
        newEl = newEl || candidates[1];
        confirmEl = confirmEl || candidates[2];
      }

      const roles = [];
      if (currentEl) {
        currentEl.setAttribute('data-accops-pw', 'current');
        roles.push('current');
      }
      if (newEl) {
        newEl.setAttribute('data-accops-pw', 'new');
        roles.push('new');
      }
      if (confirmEl) {
        confirmEl.setAttribute('data-accops-pw', 'confirm');
        roles.push('confirm');
      }

      return {
        ready: Boolean(newEl && confirmEl),
        count: candidates.length,
        roles,
      };
    })()
    """
    try:
        result = page.run_js(js)
        if isinstance(result, dict):
            return result
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[password-ops] inspect form error: %s", exc)
    return {"ready": False, "count": 0, "roles": []}


def _set_input_value_with_verify(page, role: str, value: str) -> bool:
    """向已标记的改密输入框写入密码，并在必要时回退原生 setter + 事件派发。"""
    selector = f'css:input[data-accops-pw="{role}"]'
    ele = safe_ele(page, selector, timeout=3, retries=2)
    if ele:
        try:
            safe_input(ele, value, page=page, clear_first=True)
        except CancelledError:
            raise
        except Exception as exc:
            check_active_cancel()
            logger.debug("[password-ops] safe_input failed for role=%s: %s", role, exc)

    if not hasattr(page, "run_js"):
        return bool(ele)

    # 校验并必要时用原生 HTMLInputElement value setter 兜底，触发 Google Wiz 表单监听
    verify_js = f"""
    return (() => {{
      const el = document.querySelector('input[data-accops-pw="{role}"]');
      if (!el) return false;
      const target = {json.dumps(value)};
      if (el.value !== target) {{
        el.focus();
        const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
        if (proto && proto.set) {{
          proto.set.call(el, target);
        }} else {{
          el.value = target;
        }}
        el.dispatchEvent(new Event('input', {{ bubbles: true }}));
        el.dispatchEvent(new Event('change', {{ bubbles: true }}));
      }}
      el.dispatchEvent(new Event('blur', {{ bubbles: true }}));
      return el.value === target;
    }})()
    """
    try:
        return bool(page.run_js(verify_js))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[password-ops] verify input failed for role=%s: %s", role, exc)
        return bool(ele)


def _click_change_password_submit(page) -> bool:
    """定位并点击“Change password / 更改密码”提交按钮。"""
    if hasattr(page, "run_js"):
        labels_json = json.dumps(list(_SUBMIT_BUTTON_LABELS))
        js = f"""
        return (() => {{
          const labels = {labels_json};
          for (const el of document.querySelectorAll('[data-accops-pw-submit]')) {{
            el.removeAttribute('data-accops-pw-submit');
          }}
          const isVisible = (el) => {{
            if (!el || el.disabled) return false;
            if (el.getAttribute('aria-disabled') === 'true') return false;
            if (el.closest('[aria-hidden="true"]')) return false;
            const style = window.getComputedStyle(el);
            if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
            const rect = el.getBoundingClientRect();
            return rect.width > 10 && rect.height > 10;
          }};
          const newInput = document.querySelector('input[data-accops-pw="new"]');
          const formRoot = newInput ? newInput.closest('form') : null;
          const formButtons = formRoot
            ? Array.from(formRoot.querySelectorAll('button, input[type="submit"], [role="button"]')).filter(isVisible)
            : [];
          const allButtons = Array.from(document.querySelectorAll('button, input[type="submit"], [role="button"]'))
            .filter(isVisible);

          const matchByLabel = (btn) => {{
            const txt = (btn.innerText || btn.value || btn.getAttribute('aria-label') || '').trim().toLowerCase();
            return labels.some((label) => txt === label || txt.includes(label));
          }};
          let target = formButtons.find(matchByLabel) || allButtons.find(matchByLabel);
          if (!target && formButtons.length > 0) {{
            target = formButtons.find((btn) => (btn.type || '').toLowerCase() === 'submit');
          }}
          if (!target) return false;
          target.setAttribute('data-accops-pw-submit', '1');
          target.scrollIntoView({{ block: 'center', inline: 'center' }});
          return true;
        }})()
        """
        try:
            marked = bool(page.run_js(js))
            if marked:
                btn = safe_ele(page, 'css:[data-accops-pw-submit="1"]', timeout=2, retries=1)
                if btn and safe_click(btn, page=page):
                    return True
                page.run_js(
                    "return (() => { const b = document.querySelector('[data-accops-pw-submit=\"1\"]'); if (b) { b.click(); return true; } return false; })()"
                )
                return True
        except CancelledError:
            raise
        except Exception as exc:
            check_active_cancel()
            logger.debug("[password-ops] submit button js lookup failed: %s", exc)

    for selector in (
        "text:Change password",
        "text:更改密码",
        "text:變更密碼",
        'css:form button[type="submit"]',
    ):
        btn = safe_ele(page, selector, timeout=1, retries=1)
        if btn and safe_click(btn, page=page):
            return True
    return False


def _click_confirm_dialog_if_present(page) -> bool:
    """处理改密提交后可能出现的确认弹窗（如“部分设备将退出登录，确认更改密码”）。"""
    if not hasattr(page, "run_js"):
        return False

    confirm_json = json.dumps(list(_CONFIRM_DIALOG_LABELS))
    cancel_json = json.dumps(list(_CANCEL_DIALOG_LABELS))
    js = f"""
    return (() => {{
      const confirmLabels = {confirm_json};
      const cancelLabels = {cancel_json};
      const isVisible = (el) => {{
        if (!el || el.disabled) return false;
        if (el.getAttribute('aria-disabled') === 'true') return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 10 && rect.height > 10;
      }};
      const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"]')).filter(isVisible);
      for (const dialog of dialogs) {{
        const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]')).filter(isVisible);
        for (const btn of buttons) {{
          const txt = (btn.innerText || btn.getAttribute('aria-label') || '').trim().toLowerCase();
          if (!txt) continue;
          if (cancelLabels.some((c) => txt === c || txt.includes(c))) continue;
          if (confirmLabels.some((ok) => txt === ok || txt.includes(ok))) {{
            btn.click();
            return true;
          }}
        }}
      }}
      return false;
    }})()
    """
    try:
        return bool(page.run_js(js))
    except CancelledError:
        raise
    except Exception:
        check_active_cancel()
        return False


def _read_visible_form_errors(page) -> list[str]:
    """读取页面上可见的 alert / 校验报错文案。"""
    if not hasattr(page, "run_js"):
        return []

    js = r"""
    return (() => {
      const isVisible = (el) => {
        if (!el) return false;
        if (el.closest('[aria-hidden="true"]')) return false;
        const style = window.getComputedStyle(el);
        if (!style || style.display === 'none' || style.visibility === 'hidden') return false;
        const rect = el.getBoundingClientRect();
        return rect.width > 0 && rect.height > 0;
      };
      const seen = new Set();
      const out = [];
      const nodes = document.querySelectorAll('[role="alert"], [aria-live="assertive"], .o6cuMc, .OyEIQ');
      for (const node of nodes) {
        if (!isVisible(node)) continue;
        const txt = (node.innerText || '').trim();
        if (txt && txt.length >= 2 && !seen.has(txt)) {
          seen.add(txt);
          out.push(txt);
        }
      }
      return out;
    })()
    """
    try:
        res = page.run_js(js)
        if isinstance(res, list):
            return [str(x).strip() for x in res if str(x).strip()]
    except CancelledError:
        raise
    except Exception:
        check_active_cancel()
        pass
    return []


def _match_password_error(texts: list[str], body_text: str) -> str | None:
    """从页面报错中识别具体的 Google 改密拒绝原因。"""
    combined_alerts = "\n".join(texts).casefold()
    folded_body = (body_text or "").casefold()

    for keywords, message in _PASSWORD_ERROR_RULES:
        if any(kw in combined_alerts for kw in keywords):
            return message
        # 排除页面固有静态帮助文本 "Use at least 8 characters"（非报错）
        if keywords[0] == "use 8 characters or more":
            continue
        if any(kw in folded_body for kw in keywords):
            return message

    # 若存在明确的可见 alert，但未命中规则表，过滤掉非错误成功文案后直接透出
    for alert in texts:
        alert_l = alert.casefold()
        if any(ok in alert_l for ok in _PASSWORD_CHANGED_SUCCESS_MARKERS):
            continue
        if "password strength" in alert_l or "密码强度" in alert_l:
            continue
        return f"Google 改密页面报错: {alert[:160]}"

    return None


def _click_more_ways_to_verify(page) -> bool:
    """在重验证页尝试点击“More ways to verify / Try another way”切换验证方式。"""
    return click_try_another_way(page, allow_on_non_switchable=True)


def _click_password_challenge_option(page) -> bool:
    """在 challenge/selection 页面选择“输入密码”作为验证方式。"""
    for selector in (
        'css:[data-challengetype="1"]',
        "text:Enter your password",
        "text:输入密码",
        "text:輸入密碼",
    ):
        ele = safe_ele(page, selector, timeout=0.6, retries=1)
        if ele and safe_click(ele, page=page):
            wait_page_stable(page, timeout=8)
            return True
    return False


def _click_confirm_identifier_next(page) -> bool:
    """处理仅展示邮箱与 Next/Continue 的重验证过渡页。"""
    for selector in (
        'css:#identifierNext button',
        "#identifierNext",
        'css:button[type="submit"]',
        "text:Next",
        "text:Continue",
        "text:下一步",
        "text:继续",
    ):
        ele = safe_ele(page, selector, timeout=0.5, retries=1)
        if ele and safe_click(ele, page=page):
            wait_page_stable(page, timeout=8)
            return True
    return False


def _click_google_password_nav(page) -> bool:
    """若落在 myaccount 首页，尝试点击左侧 Google password 入口。"""
    for selector in (
        'css:a[href*="signinoptions/password"]',
        "text:Google password",
        "text:My password",
        "text:Google 密码",
    ):
        ele = safe_ele(page, selector, timeout=0.8, retries=1)
        if ele and safe_click(ele, page=page):
            wait_page_stable(page, timeout=10)
            return True
    return False


def _ensure_at_password_form(
    page,
    *,
    email: str,
    current_password: str,
    totp_secret: str,
    recovery_email: str,
    tracker: StepTracker,
    cancel_token=None,
    timeout: float = 45.0,
) -> AutomationResult | None:
    """导航并完成必要的登录/重验证，直到到达可填写的改密表单页。

    Returns:
        None 表示已成功就绪（改密表单可见）；否则返回失败的 AutomationResult。
    """
    deadline = time.monotonic() + timeout
    has_totp = bool(totp_secret)
    last_pwd_at = 0.0
    last_totp_at = 0.0
    totp_wrong_retries = 0
    tried_login = False
    more_ways_attempts = 0
    last_more_ways_at = 0.0
    last_more_ways_url = ""
    selection_more_ways_urls: set[str] = set()
    select_auth_attempts = 0
    last_select_auth_at = 0.0
    last_select_auth_url = ""
    interstitial_skip_attempts = 0
    last_interstitial_skip_at = 0.0
    last_interstitial_skip_url = ""
    nav_retries = 0
    manual_blocker_since: float | None = None
    manual_blocker_code: str = ""
    captcha_solve_attempted = False

    while time.monotonic() < deadline:
        if cancel_token:
            cancel_token.check()

        url, html, text = _page_text_snapshot(page)
        url_l = url.casefold()

        # 1. 目标表单已可见
        if _is_on_password_change_url(url) or _is_myaccount_google_url(url_l):
            form_info = _inspect_password_form(page)
            if form_info.get("ready"):
                tracker.step("到达修改密码页面", "ok", "已定位新密码与确认密码输入框")
                return None

        # 1b. myaccount 登录后引导/验证插页（如 Selfie for sign-in / Passkey 引导）：主动点击跳过
        _, url_path = _url_host_path(url_l)
        if (
            _is_myaccount_interstitial_url(url_l)
            and url_path != "/intro"
            and not url_path.startswith("/intro/")
        ):
            now = time.monotonic()
            if url_l != last_interstitial_skip_url:
                interstitial_skip_attempts = 0
            if interstitial_skip_attempts < 3 and (
                url_l != last_interstitial_skip_url or now - last_interstitial_skip_at >= 2.0
            ):
                skipped = _click_login_skip(page)
                if skipped:
                    interstitial_skip_attempts += 1
                    last_interstitial_skip_at = time.monotonic()
                    last_interstitial_skip_url = url_l
                    manual_blocker_since = None
                    tracker.step("跳过引导页", "info", skipped)
                    wait_page_stable(page, timeout=8)
                    continue

        # 2. 冷登录态：调用成熟登录流后再回到改密页
        if _is_cold_login_page(url, html, text, email):
            if tried_login:
                clean_url = _sanitize_url_for_display(url)
                return tracker.result(
                    False,
                    f"登录态未能进入改密页面（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 检查",
                    step="login",
                    extra={"needs_manual": True, "current_url": clean_url},
                    error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                )
            tried_login = True
            tracker.step("登录 Google 账号", "info", email)
            outcome = login_with_detail(
                page,
                email,
                current_password,
                totp_secret,
                recovery_email,
                on_step=tracker.step,
                cancel_token=cancel_token,
            )
            if not outcome.success:
                return tracker.result(
                    False,
                    outcome.reason or "Google 登录失败，无法继续修改密码",
                    step=outcome.step or "login",
                    extra={
                        "needs_manual": outcome.needs_manual,
                        "current_url": outcome.url,
                        "reason_code": outcome.error_code,
                    },
                    error_code=_LOGIN_ERROR_CODE_MAP.get(outcome.error_code),
                )
            tracker.step("进入改密页面", "info", "signinoptions/password")
            safe_navigate(page, with_google_hl(GOOGLE_PASSWORD_CHANGE_URL), min_wait=1.5)
            continue

        # 3. 停留在 myaccount 其他页（如首页），尝试点入口或再跳一次
        if _is_on_myaccount_non_password_url(url):
            if nav_retries < 2:
                nav_retries += 1
                if not _click_google_password_nav(page):
                    safe_navigate(page, with_google_hl(GOOGLE_PASSWORD_CHANGE_URL), min_wait=1.5)
                continue

        # 4. 在 accounts.google.com 重验证挑战页（Verify it's you）
        if _is_accounts_google_url(url_l):
            text_l = (text or "").casefold()
            is_totp_page = _is_authenticator_totp_page(page, url_l, text_l)

            # 4a-totp. Authenticator 页面的明确错误处理（必须在通用诊断前，避免 "get a verification code" 误判为短信验证）
            if is_totp_page:
                totp_error_visible = last_totp_at > 0 and any(
                    marker in text_l
                    for marker in ("wrong code", "invalid code", "验证码有误", "代码不正确", "驗證碼有誤")
                )
                # 刚提交完新验证码的 2.5 秒内，页面可能仍残留上一次的 "Wrong code" 文案
                if totp_error_visible and time.monotonic() - last_totp_at < 2.5:
                    _sleep_cancellable(0.5, cancel_token)
                    continue
                if totp_error_visible:
                    # Google 拒绝验证码：不复用旧码，等下一个 TOTP 周期重新计算新的 6 位码重试一次
                    if has_totp and totp_wrong_retries < 1:
                        totp_wrong_retries += 1
                        tracker.step("2FA 验证码校验失败", "info", "等待下一个 TOTP 周期，重新计算新验证码后重试")
                        if enter_totp(page, totp_secret, timeout=3):
                            last_totp_at = time.monotonic()
                            deadline = max(deadline, last_totp_at + 45.0)
                            manual_blocker_since = None
                            tracker.step("身份重验证 (2FA)", "ok", "已重新提交新的 Google Authenticator 验证码")
                            continue
                    return tracker.result(
                        False,
                        "2FA (Google Authenticator) 验证码校验失败（已自动改用新验证码重试）；"
                        "请核对账号 TOTP 密钥是否已更换或容器系统时间是否正确，也可打开远程桌面 (noVNC) 手动输入",
                        step="totp",
                        extra={"needs_manual": True, "current_url": _sanitize_url_for_display(url)},
                        error_code=ErrorCode.INVALID_CREDENTIALS,
                    )
                if has_totp:
                    if time.monotonic() - last_totp_at >= 10:
                        if enter_totp(page, totp_secret, timeout=3):
                            last_totp_at = time.monotonic()
                            manual_blocker_since = None
                            tracker.step("身份重验证 (2FA)", "ok", "已提交 Google Authenticator 验证码")
                            continue
                    # 已提交 TOTP 等待跳转期间，不要触发通用 blocker
                    _sleep_cancellable(0.5, cancel_token)
                    continue
                if (
                    current_password
                    and more_ways_attempts < 3
                    and (url_l != last_more_ways_url or time.monotonic() - last_more_ways_at >= 3.5)
                ):
                    if _click_more_ways_to_verify(page):
                        more_ways_attempts += 1
                        last_more_ways_at = time.monotonic()
                        last_more_ways_url = url_l
                        manual_blocker_since = None
                        tracker.step("切换验证方式", "info", "账号未配置 2FA，尝试改用其他验证方式")
                        continue
                return tracker.result(
                    False,
                    "Google 要求输入 Google Authenticator 验证码，但该账号未配置 2FA 密钥；请补充密钥或打开远程桌面 (noVNC) 手动完成验证",
                    step="totp",
                    extra={"needs_manual": True, "current_url": _sanitize_url_for_display(url)},
                    error_code=ErrorCode.INVALID_CREDENTIALS,
                )

            # 4a. 优先检查不可自动恢复的明确错误（密码错误 / reCAPTCHA / 账号停用）
            diagnosed = diagnose_google_login_state(
                url,
                html,
                text,
                has_totp=has_totp,
                phase="reauth",
            )
            if diagnosed is not None and diagnosed.error_code in {
                "invalid_credentials",
                "captcha_required",
                "login_rejected",
                "account_abandoned",
            }:
                if diagnosed.error_code == "captcha_required" and not captcha_solve_attempted:
                    captcha_solve_attempted = True
                    if solve_recaptcha_if_enabled(
                        page,
                        task_label="修改密码",
                        on_step=tracker.step,
                        cancel_token=cancel_token,
                    ):
                        deadline = max(deadline, time.monotonic() + 30.0)
                        manual_blocker_since = None
                        manual_blocker_code = ""
                        wait_page_stable(page, timeout=5)
                        _sleep_cancellable(0.3, cancel_token)
                        continue
                    current_url, current_html, current_text = _page_text_snapshot(page)
                    latest = diagnose_google_login_state(
                        current_url,
                        current_html,
                        current_text,
                        has_totp=has_totp,
                        phase="reauth",
                    )
                    if latest is not None and latest.error_code == "account_abandoned":
                        diagnosed = latest
                return tracker.result(
                    False,
                    diagnosed.reason,
                    step=diagnosed.step or "reauth",
                    extra={
                        "needs_manual": diagnosed.needs_manual,
                        "current_url": diagnosed.url,
                        "reason_code": diagnosed.error_code,
                    },
                    error_code=_LOGIN_ERROR_CODE_MAP.get(diagnosed.error_code),
                )

            # 4b. challenge/selection：优先选 Authenticator，其次选输入当前密码
            if is_selection_challenge_url(url_l):
                now = time.monotonic()
                if selection_without_authenticator(
                    page,
                    url,
                    text,
                    expanded=(
                        url_l in selection_more_ways_urls
                        or more_ways_attempts >= 3
                    ),
                ):
                    return tracker.result(
                        False,
                        ABANDONED_STOP_MESSAGE,
                        step="reauth",
                        extra={
                            "needs_manual": False,
                            "current_url": _sanitize_url_for_display(url),
                        },
                        error_code=ErrorCode.ACCOUNT_ABANDONED,
                    )
                if (
                    has_totp
                    and select_auth_attempts < 3
                    and (url_l != last_select_auth_url or now - last_select_auth_at >= 3.0)
                ):
                    if select_authenticator_option(page, timeout=2.0):
                        select_auth_attempts += 1
                        last_select_auth_at = time.monotonic()
                        last_select_auth_url = url_l
                        manual_blocker_since = None
                        if is_totp_input_page(page) and enter_totp(page, totp_secret, timeout=3):
                            last_totp_at = time.monotonic()
                            tracker.step("身份重验证 (2FA)", "ok", "已选择验证器并提交验证码")
                        else:
                            tracker.step("选择验证方式", "info", "已选择 Google Authenticator")
                        continue
                if current_password and time.monotonic() - last_pwd_at >= 8:
                    if _click_password_challenge_option(page):
                        manual_blocker_since = None
                        tracker.step("切换验证方式", "info", "已选择输入当前密码验证")
                        continue
                if (
                    (has_totp or current_password)
                    and more_ways_attempts < 3
                    and url_l not in selection_more_ways_urls
                    and (url_l != last_more_ways_url or now - last_more_ways_at >= 3.5)
                ):
                    if _click_more_ways_to_verify(page):
                        more_ways_attempts += 1
                        last_more_ways_at = time.monotonic()
                        last_more_ways_url = url_l
                        selection_more_ways_urls.add(url_l)
                        manual_blocker_since = None
                        tracker.step("切换验证方式", "info", "当前列表未显示可用方式，继续点击 Try another way")
                        continue

            # 4d. 当前密码重验证页（challenge/pwd）
            has_reauth_pwd = bool(
                safe_ele(page, 'css:input[name="Passwd"], input[type="password"]', timeout=0.2, retries=1)
            )
            if has_reauth_pwd:
                if current_password and time.monotonic() - last_pwd_at >= 8:
                    if enter_password(page, current_password, timeout=3):
                        last_pwd_at = time.monotonic()
                        manual_blocker_since = None
                        tracker.step("身份重验证 (当前密码)", "ok", "已提交当前密码")
                        continue
                elif not current_password:
                    if (
                        has_totp
                        and more_ways_attempts < 3
                        and (url_l != last_more_ways_url or time.monotonic() - last_more_ways_at >= 3.5)
                    ):
                        if _click_more_ways_to_verify(page):
                            more_ways_attempts += 1
                            last_more_ways_at = time.monotonic()
                            last_more_ways_url = url_l
                            manual_blocker_since = None
                            tracker.step("切换验证方式", "info", "尝试切换为 2FA 验证码验证")
                            continue
                    return tracker.result(
                        False,
                        "Google 要求验证当前密码，但该账号未保存当前密码",
                        step="reauth",
                        extra={"needs_manual": True, "current_url": _sanitize_url_for_display(url)},
                        error_code=ErrorCode.INVALID_CREDENTIALS,
                    )

            # 4e. confirmidentifier 过渡页
            if "confirmidentifier" in url_l and _click_confirm_identifier_next(page):
                manual_blocker_since = None
                tracker.step("确认重验证账号", "info", "已点击下一步")
                continue

            # 4f. speedbump 引导页自动跳过
            if "speedbump/" in url_l:
                skipped = _click_login_skip(page)
                if skipped:
                    manual_blocker_since = None
                    tracker.step("跳过引导页", "info", skipped)
                    wait_page_stable(page, timeout=8)
                    continue

            # 4g. 设备推送 / Passkey / 短信 / 离线安全码等非 2FA 验证：点击 Try another way 切换
            if (
                is_switchable_challenge_url(url_l)
                and (has_totp or current_password)
                and more_ways_attempts < 3
                and (url_l != last_more_ways_url or time.monotonic() - last_more_ways_at >= 3.5)
            ):
                if _click_more_ways_to_verify(page):
                    more_ways_attempts += 1
                    last_more_ways_at = time.monotonic()
                    last_more_ways_url = url_l
                    manual_blocker_since = None
                    tracker.step("切换验证方式", "info", "检测到非 2FA 二次验证，已点击 Try another way")
                    continue

            # 4h. 其他需人工介入的挑战页（给 2.5s 缓冲避开瞬时跳转）
            now = time.monotonic()
            in_switch_transition = (has_totp or current_password) and (
                (
                    last_more_ways_at > 0
                    and url_l == last_more_ways_url
                    and not is_selection_challenge_url(url_l)
                    and more_ways_attempts < 3
                    and now - last_more_ways_at < 3.5
                )
                or (
                    last_select_auth_at > 0
                    and url_l == last_select_auth_url
                    and select_auth_attempts < 3
                    and now - last_select_auth_at < 3.0
                )
            )
            if in_switch_transition:
                _sleep_cancellable(0.5, cancel_token)
                continue
            if diagnosed is not None:
                if manual_blocker_since is None or manual_blocker_code != diagnosed.error_code:
                    manual_blocker_since = now
                    manual_blocker_code = diagnosed.error_code
                elif now - manual_blocker_since >= 2.5:
                    return tracker.result(
                        False,
                        diagnosed.reason,
                        step=diagnosed.step or "reauth",
                        extra={
                            "needs_manual": diagnosed.needs_manual,
                            "current_url": diagnosed.url,
                            "reason_code": diagnosed.error_code,
                        },
                        error_code=_LOGIN_ERROR_CODE_MAP.get(diagnosed.error_code),
                    )
            else:
                manual_blocker_since = None
                manual_blocker_code = ""

        _sleep_cancellable(0.5, cancel_token)

    url, _, _ = _page_text_snapshot(page)
    clean_url = _sanitize_url_for_display(url)
    return tracker.result(
        False,
        f"等待进入 Google 修改密码页面超时（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 查看",
        step="reauth",
        extra={"needs_manual": True, "current_url": clean_url},
        error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    )


def _verify_password_change_submitted(
    page,
    *,
    email: str,
    new_password: str,
    tracker: StepTracker,
    cancel_token=None,
    timeout: float = 25.0,
) -> AutomationResult:
    """提交改密后轮询确认结果：仅在 Google 明确确认成功时返回 success=True。"""
    deadline = time.monotonic() + timeout
    confirmed_dialog = False
    left_form_since: float | None = None
    success_banner_since: float | None = None

    while time.monotonic() < deadline:
        if cancel_token:
            cancel_token.check()

        # 1. 若弹出“部分设备将退出登录，确认更改密码”对话框，自动点确认
        if not confirmed_dialog and _click_confirm_dialog_if_present(page):
            confirmed_dialog = True
            tracker.step("确认更改密码弹窗", "ok", "已确认二次弹窗")
            _sleep_cancellable(1.0, cancel_token)
            continue

        url, _html, text = _page_text_snapshot(page)
        text_l = (text or "").casefold()
        alerts = _read_visible_form_errors(page)

        # 2. 先检测明确的 Google 报错（绝不把失败误判为成功）
        err_msg = _match_password_error(alerts, text)
        if err_msg:
            tracker.step("验证改密结果", "fail", err_msg)
            return tracker.result(
                False,
                err_msg,
                step="submit_password",
                extra={"needs_manual": False, "current_url": _sanitize_url_for_display(url)},
            )

        # 3. 检测明确的 Google 成功提示（兼容跳转页与同页底部 Toast 提示）
        has_success_marker = any(marker in text_l for marker in _PASSWORD_CHANGED_SUCCESS_MARKERS)
        if has_success_marker:
            form_state = _inspect_password_form(page)
            if not form_state.get("ready") or not _is_on_password_change_url(url):
                tracker.step("验证改密结果", "ok", "Google 已确认密码修改成功")
                return tracker.result(
                    True,
                    f"密码修改成功: {email}",
                    extra={
                        "email": email,
                        "new_password": new_password,
                        "password_length": len(new_password),
                    },
                )
            now = time.monotonic()
            if success_banner_since is None:
                success_banner_since = now
            elif now - success_banner_since >= 0.8:
                tracker.step("验证改密结果", "ok", "Google 已确认密码修改成功")
                return tracker.result(
                    True,
                    f"密码修改成功: {email}",
                    extra={
                        "email": email,
                        "new_password": new_password,
                        "password_length": len(new_password),
                    },
                )
        else:
            success_banner_since = None

        # 4. 检测是否已成功跳转离开 signinoptions/password 并回到 myaccount 安全/主页
        if _is_on_myaccount_non_password_url(url):
            now = time.monotonic()
            if left_form_since is None:
                left_form_since = now
            elif now - left_form_since >= 0.8:
                tracker.step("验证改密结果", "ok", f"已跳转至 {_sanitize_url_for_display(url)}")
                return tracker.result(
                    True,
                    f"密码修改成功: {email}",
                    extra={
                        "email": email,
                        "new_password": new_password,
                        "password_length": len(new_password),
                    },
                )
        else:
            left_form_since = None

        # 5. 提交后若被退回 accounts.google.com 再次要求验证
        if _is_accounts_google_url(url):
            clean_url = _sanitize_url_for_display(url)
            return tracker.result(
                False,
                f"提交修改密码时触发了额外的 Google 验证（{clean_url or 'accounts.google.com'}），请通过远程桌面 (noVNC) 核实",
                step="submit_password",
                extra={"needs_manual": True, "current_url": clean_url},
                error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
            )

        _sleep_cancellable(0.5, cancel_token)

    url, _, _ = _page_text_snapshot(page)
    clean_url = _sanitize_url_for_display(url)
    return tracker.result(
        False,
        f"提交修改密码后未确认生效（当前页面: {clean_url or '未知'}），未覆盖原密码，请打开远程桌面 (noVNC) 核实",
        step="verify_result",
        extra={"needs_manual": True, "current_url": clean_url},
        error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    )


def change_password_sync(
    page,
    email: str,
    current_password: str,
    new_password: str,
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """在浏览器中执行 Google 账号改密，仅返回执行结果（落库由调用方在确认成功后完成）。"""
    tracker = StepTracker("change-password", on_step)

    try:
        validated_new = validate_new_password(new_password, current_password=current_password)
    except ValueError as exc:
        tracker.step("校验新密码", "fail", str(exc))
        return tracker.result(False, str(exc), step="validate")

    if cancel_token:
        cancel_token.check()

    cur_url, cur_html, cur_text = _page_text_snapshot(page)
    cur_url_l = (cur_url or "").casefold()
    if _is_on_password_change_url(cur_url) and _inspect_password_form(page).get("ready"):
        tracker.step("到达修改密码页面", "ok", "复用已打开的改密页面")
    elif (
        not totp_secret
        and _is_accounts_google_url(cur_url_l)
        and "signinoptions" in cur_url_l
        and "sessionexpired" not in cur_url_l
        and (
            "challenge/totp" in cur_url_l
            or is_selection_challenge_url(cur_url_l)
            or is_switchable_challenge_url(cur_url_l)
        )
    ):
        tracker.step("续接身份重验证", "info", _sanitize_url_for_display(cur_url) or "accounts.google.com")
    elif _is_resumable_login_page(page, cur_url, cur_html, cur_text, email):
        tracker.step("续接登录流程", "info", _sanitize_url_for_display(cur_url) or email)
        outcome = login_with_detail(
            page,
            email,
            current_password,
            totp_secret,
            recovery_email,
            on_step=tracker.step,
            cancel_token=cancel_token,
        )
        if not outcome.success:
            return tracker.result(
                False,
                outcome.reason or "Google 登录失败，无法继续修改密码",
                step=outcome.step or "login",
                extra={
                    "needs_manual": outcome.needs_manual,
                    "current_url": outcome.url,
                    "reason_code": outcome.error_code,
                },
                error_code=_LOGIN_ERROR_CODE_MAP.get(outcome.error_code),
            )
        after_url, _, _ = _page_text_snapshot(page)
        if not (_is_on_password_change_url(after_url) and _inspect_password_form(page).get("ready")):
            tracker.step("打开 Google 改密页面", "info", "myaccount.google.com/signinoptions/password")
            safe_navigate(page, with_google_hl(GOOGLE_PASSWORD_CHANGE_URL), min_wait=1.5)
    else:
        tracker.step("打开 Google 改密页面", "info", "myaccount.google.com/signinoptions/password")
        safe_navigate(page, with_google_hl(GOOGLE_PASSWORD_CHANGE_URL), min_wait=1.5)

    reauth_failure = _ensure_at_password_form(
        page,
        email=email,
        current_password=current_password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        tracker=tracker,
        cancel_token=cancel_token,
    )
    if reauth_failure is not None:
        return reauth_failure

    if cancel_token:
        cancel_token.check()

    form_info = _inspect_password_form(page)
    roles = form_info.get("roles") or []
    if "new" not in roles or "confirm" not in roles:
        url, _, _ = _page_text_snapshot(page)
        clean_url = _sanitize_url_for_display(url)
        return tracker.result(
            False,
            "未能定位到新密码和确认新密码输入框，请打开远程桌面 (noVNC) 检查页面",
            step="locate_form",
            extra={"needs_manual": True, "current_url": clean_url},
            error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
        )

    tracker.step("填写新密码", "info", f"填入 {len(validated_new)} 位新密码并确认")
    if "current" in roles and current_password:
        if not _set_input_value_with_verify(page, "current", current_password):
            return tracker.result(
                False,
                "填写当前密码输入框失败",
                step="fill_form",
                extra={"needs_manual": True},
            )

    if not _set_input_value_with_verify(page, "new", validated_new):
        return tracker.result(
            False,
            "填写新密码输入框失败",
            step="fill_form",
            extra={"needs_manual": True},
        )
    if not _set_input_value_with_verify(page, "confirm", validated_new):
        return tracker.result(
            False,
            "填写确认新密码输入框失败",
            step="fill_form",
            extra={"needs_manual": True},
        )

    _sleep_cancellable(0.6, cancel_token)
    tracker.step("填写新密码", "ok", f"已填写 {len(validated_new)} 位新密码")

    if cancel_token:
        cancel_token.check()

    tracker.step("提交修改密码", "info", "点击 Change password")
    if not _click_change_password_submit(page):
        url, _, _ = _page_text_snapshot(page)
        clean_url = _sanitize_url_for_display(url)
        return tracker.result(
            False,
            "未找到可用的“Change password / 更改密码”按钮，请打开远程桌面 (noVNC) 查看",
            step="submit_password",
            extra={"needs_manual": True, "current_url": clean_url},
            error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
        )
    tracker.step("提交修改密码", "ok", "已点击提交按钮")

    return _verify_password_change_submitted(
        page,
        email=email,
        new_password=validated_new,
        tracker=tracker,
        cancel_token=cancel_token,
    )
