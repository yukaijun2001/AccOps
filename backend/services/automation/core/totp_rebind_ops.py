"""Google 账号换绑 Authenticator (2FA) 自动化核心逻辑（DrissionPage 浏览器执行）。

流程（对应 Google Account 页面）：
1. https://myaccount.google.com/security → Security & sign-in
2. 点击 Authenticator 进入 Authenticator app 页面
3. 点击 Change authenticator app
4. 弹窗内点击 Can't scan it? 显示 setup key
5. 从页面可见文本动态读取新的 setup key（不截图、不写死）
6. 点击 Next → 用新密钥生成 6 位 TOTP → 填入 → 点击 Verify
7. 仅在 Google 明确确认成功后，通过 AutomationResult.private["new_totp_secret"]
   把新密钥交给调用方落库

安全约束：
- 新密钥 / 验证码绝不写入日志、步骤消息、extra 或 WebSocket 结果；
- 新密钥与旧密钥相同则拒绝提交（可关闭弹窗重开重试一次）；
- 人机验证、超时、明确失败都不返回新密钥，本地旧密钥保持不变；
- setup key 已显示但中途遇到人机验证时，暂存到进程内 pending cache（15 分钟 TTL），
  仅供同进程人工完成验证后续跑，不落盘、不打印日志。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time

from core.parsing import with_google_hl
from services.account_abandoned import ABANDONED_STOP_MESSAGE
from services.auth_steps import (
    click_try_another_way,
    enter_password,
    enter_totp,
    is_selection_challenge_url,
    is_switchable_challenge_url,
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
    _is_accounts_google_url,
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
from services.recaptcha_solver import solve_recaptcha_if_enabled
from services.totp_guard import (
    claim_totp_code,
    is_valid_totp_key,
    normalize_totp_key,
    release_totp_code,
)

logger = logging.getLogger(__name__)

GOOGLE_SECURITY_URL = "https://myaccount.google.com/security"
GOOGLE_AUTHENTICATOR_URL = "https://myaccount.google.com/signinoptions/authenticator"

_REBIND_RESUME_ACTION = "rebind-2fa"

# 结果判定时序（可被单测覆盖）
POST_SUBMIT_SETTLE_SECONDS = 1.2
SUCCESS_STABILITY_SECONDS = 0.8
ERROR_STABILITY_SECONDS = 0.8
ACTION_RATE_LIMIT_SECONDS = 1.2

_LOGIN_ERROR_CODE_MAP: dict[str, ErrorCode] = {
    "captcha_required": ErrorCode.CAPTCHA_REQUIRED,
    "manual_verification_required": ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    "invalid_credentials": ErrorCode.INVALID_CREDENTIALS,
    "login_rejected": ErrorCode.LOGIN_REJECTED,
    "account_abandoned": ErrorCode.ACCOUNT_ABANDONED,
}

# 弹窗内按钮文案（全小写比对；弯引号会被 JS norm() 统一成直引号）
_CHANGE_APP_LABELS = (
    "change authenticator app",
    "change authenticator",
    "更改身份验证器应用",
    "更改驗證器應用程式",
    "更换身份验证器应用",
    "更换身份验证器",
    "認証アプリを変更",
    "인증 앱 변경",
)
_CANT_SCAN_LABELS = (
    "can't scan it?",
    "can't scan it",
    "无法扫描",
    "無法掃描",
    "スキャンできない場合",
)
_NEXT_LABELS = ("next", "下一步", "繼續", "继续", "次へ", "다음")
_VERIFY_LABELS = ("verify", "验证", "驗證", "確認", "확인")
_CANCEL_LABELS = ("cancel", "取消", "キャンセル", "취소")
_BACK_EXCLUDES = ("back", "cancel", "取消", "返回", "戻る", "뒤로")

# 换绑结果页的明确失败文案
_WRONG_CODE_MARKERS = (
    "wrong code",
    "invalid code",
    "code is incorrect",
    "incorrect code",
    "wrong number of digits",
    "incorrect number of digits",
    "wrong number of characters",
    "验证码有误",
    "验证码错误",
    "代码不正确",
    "驗證碼有誤",
    "驗證碼錯誤",
    "認証コードが正しくありません",
    "잘못된 코드",
)
_GENERIC_ERROR_MARKERS = (
    "something went wrong",
    "something's not right",
    "something’s not right",
    "couldn't update",
    "couldn’t update",
    "couldn't change",
    "couldn’t change",
    "can't change",
    "can’t change",
    "try again later",
    "出了点问题",
    "出了點問題",
    "无法更改",
    "無法更改",
    "请稍后重试",
    "請稍後重試",
)
_SUCCESS_MARKERS = (
    "authenticator app changed",
    "authenticator app updated",
    "authenticator updated",
    "authenticator was changed",
    "2-step verification updated",
    "two-step verification updated",
    "you're all set",
    "you’re all set",
    "身份验证器已更新",
    "身份验证器应用已更改",
    "两步验证已更新",
    "兩步驗證已更新",
)


# ---------------------------------------------------------------------------
# 进程内 pending cache：setup key 已读取但尚未确认成功时，供人工验证后续跑
# ---------------------------------------------------------------------------

_PENDING_TTL_SECONDS = 900.0
_pending_lock = threading.Lock()
_pending_setups: dict[str, tuple[str, float]] = {}


def _pending_key(email: str, account_id, old_secret: str) -> str:
    old_fp = hashlib.sha256(normalize_totp_key(old_secret).encode("utf-8")).hexdigest()[:24]
    owner = f"id:{account_id}" if account_id is not None else f"email:{(email or '').strip().casefold()}"
    return f"{owner}|{old_fp}"


def _store_pending_new_secret(email: str, account_id, old_secret: str, new_secret: str) -> None:
    key = _pending_key(email, account_id, old_secret)
    now = time.monotonic()
    with _pending_lock:
        stale = [k for k, (_, ts) in _pending_setups.items() if now - ts > _PENDING_TTL_SECONDS]
        for k in stale:
            _pending_setups.pop(k, None)
        _pending_setups[key] = (normalize_totp_key(new_secret), now)


def _load_pending_new_secret(email: str, account_id, old_secret: str) -> str:
    key = _pending_key(email, account_id, old_secret)
    with _pending_lock:
        item = _pending_setups.get(key)
        if not item:
            return ""
        secret, ts = item
        if time.monotonic() - ts > _PENDING_TTL_SECONDS:
            _pending_setups.pop(key, None)
            return ""
        return secret


def _clear_pending_new_secret(email: str, account_id, old_secret: str) -> None:
    with _pending_lock:
        _pending_setups.pop(_pending_key(email, account_id, old_secret), None)


def clear_pending_totp_rebinds() -> None:
    """清空进程内待确认新密钥缓存（测试用）。"""
    with _pending_lock:
        _pending_setups.clear()


# ---------------------------------------------------------------------------
# setup key 文本解析
# ---------------------------------------------------------------------------

_BASE32_LINE_RE = re.compile(r"^[A-Za-z2-7][A-Za-z2-7 \-]*[A-Za-z2-7]$")


def _parse_setup_key_line(line: str) -> str:
    """解析形如 `p7q7 vak4 q2vb ...` 的 setup key 行，非法返回空串。"""
    raw = (line or "").strip().strip("-•*:：`'\" ")
    if not raw or len(raw) > 80:
        return ""
    if not _BASE32_LINE_RE.fullmatch(raw):
        return ""
    parts = [p for p in re.split(r"[\s\-]+", raw) if p]
    if not parts:
        return ""
    if len(parts) == 1:
        key = normalize_totp_key(parts[0])
        if not is_valid_totp_key(key):
            return ""
        # 英文页脚拼接串（如 Google 页面底部的 "PrivacyTermsHelpAbout"）同样是
        # 16~64 位的纯字母 Base32 串，会被 is_valid_totp_key 误判成密钥。
        # 真实 setup key 32 位内几乎必含数字，过短的纯字母串一律不算。
        if not any(ch.isdigit() for ch in key) and len(key) < 32:
            return ""
        return key
    lengths = {len(p) for p in parts}
    if len(lengths) != 1:
        return ""
    group_len = lengths.pop()
    if group_len < 4 or group_len > 8:
        return ""
    joined = "".join(parts)
    if not is_valid_totp_key(joined):
        return ""
    # 多组纯字母英文句子同样能通过 Base32 字符集校验；真实 setup key 32 位内几乎必含数字
    if not any(ch.isdigit() for ch in joined) and len(joined) < 32:
        return ""
    return normalize_totp_key(joined)


def _extract_setup_key(text: str) -> str:
    """从 Google 弹窗可见文本中提取 setup key（已规范化为大写、无空格）。"""
    lines = [ln.strip() for ln in str(text or "").splitlines() if ln and ln.strip()]
    # 1) 优先取 "this key / setup key" 提示语后面几行
    for idx, line in enumerate(lines):
        low = line.replace("’", "'").casefold()
        if ("this key" in low or "setup key" in low or "set up key" in low) and "?" not in low:
            for nxt in lines[idx + 1: idx + 4]:
                key = _parse_setup_key_line(nxt)
                if key:
                    return key
    # 2) 任意一行形如 Base32 分组的独立行
    for line in lines:
        key = _parse_setup_key_line(line)
        if key:
            return key
    # 3) 同一行内联形式："... this key: XXXX XXXX ..."
    flat = re.sub(r"\s+", " ", str(text or ""))
    match = re.search(
        r"(?:this key|setup key)[^A-Za-z2-7]{0,12}([A-Za-z2-7]{2,8}(?:[ \-][A-Za-z2-7]{2,8}){3,15})",
        flat,
        re.IGNORECASE,
    )
    if match:
        key = _parse_setup_key_line(match.group(1))
        if key:
            return key
    return ""


def _contains_any(haystack: str, needles) -> bool:
    return any(needle in haystack for needle in needles)


def _match_rebind_error(text_l: str) -> tuple[str, str]:
    """返回 (错误类型, 提示文案)；无错误返回 ("", "")。"""
    if _contains_any(text_l, _WRONG_CODE_MARKERS):
        return "wrong_code", "Google 拒绝了换绑 2FA 验证码"
    if _contains_any(text_l, _GENERIC_ERROR_MARKERS):
        return "generic", "Google 返回换绑 2FA 异常"
    return "", ""


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _sleep_cancellable(seconds: float, cancel_token=None) -> None:
    sleep_active_cancel(max(0.0, seconds), cancel_token)


def _is_authenticator_path(path: str) -> bool:
    return (
        path.startswith("/signinoptions/authenticator")
        or path.startswith("/signinoptions/two-step-verification")
        or path.startswith("/signinoptions/totp")
        # Google 新版两步验证页面路径（重验证后跳转的落地页）：
        # /two-step-verification/authenticator?continue=...&rapt=...
        or path.startswith("/two-step-verification")
    )


def _is_security_path(path: str) -> bool:
    return path == "/security" or path.startswith("/security/")


def _is_cold_login_page(url: str, html: str, text: str, email: str) -> bool:
    """判断是否需要走完整账号登录流程（而不是已登录态的 Verify it's you 重验证）。"""
    url_l = (url or "").casefold()
    html_l = (html or "").casefold()
    text_l = (text or "").casefold()
    host, path = _url_host_path(url_l)
    if host == "myaccount.google.com" and (
        path == "/intro" or path.startswith("/intro/") or "account/about" in path
    ):
        return True
    if host != "accounts.google.com":
        return False
    if any(m in path for m in ("/identifier", "accountchooser", "servicelogin")):
        if "/challenge/" not in path and "confirmidentifier" not in path:
            return True
    if 'id="identifierid"' in html_l and "/challenge/" not in path:
        return True
    candidates = _email_identity_candidates(email)
    has_identity = any(c in html_l or c in text_l for c in candidates)
    return not has_identity and "/challenge/" not in path


def _is_totp_challenge_page(page, url_l: str, text_l: str) -> bool:
    """识别 accounts.google.com 的 Authenticator 验证码页。"""
    if is_switchable_challenge_url(url_l) or is_selection_challenge_url(url_l):
        return False
    if any(m in url_l for m in ("challenge/pwd", "challenge/recaptcha", "challenge/captcha")):
        return False
    if "challenge/totp" in url_l:
        return True
    return ("authenticator" in text_l or "验证器" in text_l or "驗證器" in text_l) and bool(
        safe_ele(page, 'css:input[type="tel"]:not(#phoneNumberId)', timeout=0.2, retries=1)
    )


def _click_password_challenge_option(page) -> bool:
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


# ---------------------------------------------------------------------------
# 页面 JS 交互
# ---------------------------------------------------------------------------

_JS_HELPERS = r"""
  const norm = (s) => (s || '').replace(/[\u2018\u2019\u201B`]/g, "'").replace(/\s+/g, ' ').trim().toLowerCase();
  const isVisible = (el) => {
    if (!el || el.disabled) return false;
    if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return false;
    if (el.closest && el.closest('[aria-hidden="true"]')) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
    const rect = el.getBoundingClientRect();
    return rect.width > 8 && rect.height > 8;
  };
"""


def _read_dialog(page) -> dict:
    """返回当前可见模态框文本；无模态框返回 {"has_dialog": False, "text": ""}。"""
    if not hasattr(page, "run_js"):
        return {"has_dialog": False, "text": ""}
    js = (
        "return (() => {\n"
        + _JS_HELPERS
        + r"""
  const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [aria-modal="true"]')).filter(isVisible);
  if (!dialogs.length) return { has_dialog: false, text: '' };
  const dialog = dialogs[dialogs.length - 1];
  return { has_dialog: true, text: dialog.innerText || '' };
})()
"""
    )
    try:
        result = page.run_js(js)
        if isinstance(result, dict):
            return {
                "has_dialog": bool(result.get("has_dialog")),
                "text": str(result.get("text") or ""),
            }
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[rebind-2fa] 读取弹窗状态失败: %s", exc)
    return {"has_dialog": False, "text": ""}


def _click_authenticator_entry(page) -> bool:
    """在 Security 页面点击 Authenticator 入口（避开 Google prompt / Passkeys 等）。"""
    if hasattr(page, "run_js"):
        js = (
            "return (() => {\n"
            + _JS_HELPERS
            + r"""
  for (const el of document.querySelectorAll('[data-accops-rebind-entry]')) el.removeAttribute('data-accops-rebind-entry');
  const anchors = Array.from(document.querySelectorAll(
    'a[href*="signinoptions/authenticator"], a[href*="signinoptions/totp"], a[href*="signinoptions/two-step-verification"]'
  )).filter(isVisible);
  let target = anchors.length ? anchors[0] : null;
  if (!target) {
    const candidates = Array.from(
      document.querySelectorAll('a, button, [role="link"], [role="button"], [jsaction]')
    ).filter(isVisible);
    target = candidates.find((el) => {
      const t = norm(el.innerText || el.getAttribute('aria-label') || '');
      if (!t) return false;
      if (t.includes('google prompt') || t.includes('passkey') || t.includes('backup code')) return false;
      if (t.includes('security key') || t.includes('recovery')) return false;
      if (t.includes('change authenticator app') || t.includes('scan it')) return false;
      return t === 'authenticator' || t === 'authenticator app' || t.startsWith('authenticator ');
    }) || null;
  }
  if (!target) return false;
  target.setAttribute('data-accops-rebind-entry', '1');
  target.scrollIntoView({ block: 'center', inline: 'center' });
  return true;
})()
"""
        )
        try:
            marked = bool(page.run_js(js))
        except CancelledError:
            raise
        except Exception as exc:
            check_active_cancel()
            logger.debug("[rebind-2fa] 标记 Authenticator 入口失败: %s", exc)
            marked = False
        if marked:
            entry = safe_ele(page, 'css:[data-accops-rebind-entry="1"]', timeout=1.5, retries=1)
            if entry and safe_click(entry, page=page):
                return True
            try:
                if bool(page.run_js(
                    "return (() => { const el = document.querySelector('[data-accops-rebind-entry=\"1\"]'); "
                    "if (el) { el.click(); return true; } return false; })()"
                )):
                    return True
            except CancelledError:
                raise
            except Exception:
                check_active_cancel()
    for selector in (
        'css:a[href*="signinoptions/authenticator"]',
        'css:a[href*="signinoptions/two-step-verification"]',
    ):
        ele = safe_ele(page, selector, timeout=0.5, retries=1)
        if ele and safe_click(ele, page=page):
            return True
    return False


def _click_button(page, labels, *, exclude=(), timeout: float = 1.5) -> bool:
    """在当前可见弹窗内（无弹窗时在整页）查找并点击匹配文案的按钮。"""
    label_list = [str(label).strip().casefold() for label in labels if str(label).strip()]
    exclude_list = [str(label).strip().casefold() for label in exclude if str(label).strip()]
    if not label_list:
        return False
    if hasattr(page, "run_js"):
        js = (
            "return (() => {\n"
            + _JS_HELPERS
            + r"""
  const labels = __LABELS__;
  const exclude = __EXCLUDE__;
  for (const el of document.querySelectorAll('[data-accops-rebind-btn]')) el.removeAttribute('data-accops-rebind-btn');
  const dialogs = Array.from(
    document.querySelectorAll('[role="dialog"], [aria-modal="true"]')
  ).filter(isVisible);
  const roots = dialogs.length ? [dialogs[dialogs.length - 1]] : [document];
  const seen = new Set();
  const buttons = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('button, [role="button"], a, input[type="submit"]')) {
      if (!seen.has(el) && isVisible(el)) { seen.add(el); buttons.push(el); }
    }
  }
  const textOf = (el) => norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
  const isExcluded = (t) => exclude.some((l) => t === l || t.includes(l));
  let target = buttons.find((b) => {
    const t = textOf(b);
    return t && !isExcluded(t) && labels.includes(t);
  });
  if (!target) {
    target = buttons.find((b) => {
      const t = textOf(b);
      if (!t || isExcluded(t)) return false;
      return labels.some((l) => t === l || t.includes(l));
    });
  }
  if (!target) return false;
  target.setAttribute('data-accops-rebind-btn', '1');
  target.scrollIntoView({ block: 'center', inline: 'center' });
  return true;
})()
"""
        )
        js = js.replace("__LABELS__", json.dumps(label_list)).replace("__EXCLUDE__", json.dumps(exclude_list))
        try:
            marked = bool(page.run_js(js))
        except CancelledError:
            raise
        except Exception as exc:
            check_active_cancel()
            logger.debug("[rebind-2fa] 定位按钮失败: %s", exc)
            marked = False
        if marked:
            btn = safe_ele(page, 'css:[data-accops-rebind-btn="1"]', timeout=timeout, retries=1)
            if btn and safe_click(btn, page=page):
                return True
            try:
                if bool(page.run_js(
                    "return (() => { const b = document.querySelector('[data-accops-rebind-btn=\"1\"]'); "
                    "if (b) { b.click(); return true; } return false; })()"
                )):
                    return True
            except CancelledError:
                raise
            except Exception:
                check_active_cancel()
    for label in label_list:
        ele = safe_ele(page, f"text:{label}", timeout=0.5, retries=1)
        if ele and safe_click(ele, page=page):
            return True
    return False


def _mark_code_input(page) -> bool:
    """标记当前可见的 6 位验证码输入框，返回是否找到。"""
    if not hasattr(page, "run_js"):
        return False
    js = (
        "return (() => {\n"
        + _JS_HELPERS
        + r"""
  for (const el of document.querySelectorAll('[data-accops-rebind-code]')) el.removeAttribute('data-accops-rebind-code');
  const dialogs = Array.from(
    document.querySelectorAll('[role="dialog"], [aria-modal="true"]')
  ).filter(isVisible);
  const root = dialogs.length ? dialogs[dialogs.length - 1] : document;
  const inputs = Array.from(root.querySelectorAll('input')).filter(isVisible).filter((el) => {
    const t = (el.type || 'text').toLowerCase();
    if (t === 'hidden' || t === 'checkbox' || t === 'radio' || t === 'password' || t === 'submit' || t === 'button') return false;
    if ((el.id || '') === 'phoneNumberId' || (el.name || '').toLowerCase() === 'phonenumber') return false;
    const ac = (el.autocomplete || '').toLowerCase();
    const name = (el.name || '').toLowerCase();
    if (ac === 'one-time-code' || name === 'totppin' || name === 'code' || name === 'pin') return true;
    // Google 新版验证码弹窗：<input id="c0" placeholder="Enter Code" autocomplete="off">
    // 没有 maxlength / inputmode / autocomplete 特征，只能按 placeholder 识别。
    const ph = (el.getAttribute('placeholder') || '').toLowerCase();
    if (/enter\\s*(the\\s*)?code|verification\\s*code|6[- ]?digit|验证码|驗證碼|コード|코드|código/.test(ph)) return true;
    if (t === 'tel' || t === 'text' || t === 'number') {
      const ml = parseInt(el.getAttribute('maxlength') || '0', 10);
      if (ml === 6 || (el.inputMode || '').toLowerCase() === 'numeric') return true;
    }
    return false;
  });
  if (!inputs.length && dialogs.length) {
    // 兜底：验证码弹窗内可见的文本输入框（无搜索/邮箱等其它输入）即验证码框。
    const fallback = Array.from(root.querySelectorAll('input')).filter(isVisible).filter((el) => {
      const t = (el.type || 'text').toLowerCase();
      if (!(t === 'tel' || t === 'text' || t === 'number')) return false;
      const ph = (el.getAttribute('placeholder') || '').toLowerCase();
      if (ph.includes('search') || ph.includes('搜索')) return false;
      return !(el.value && el.value.includes('@'));
    });
    if (fallback.length === 1) inputs.push(fallback[0]);
  }
  let target = inputs.find((el) =>
    (el.name || '').toLowerCase() === 'totppin' || (el.autocomplete || '').toLowerCase() === 'one-time-code'
  ) || inputs[0];
  if (!target) return false;
  target.setAttribute('data-accops-rebind-code', '1');
  target.scrollIntoView({ block: 'center', inline: 'center' });
  return true;
})()
"""
    )
    try:
        return bool(page.run_js(js))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[rebind-2fa] 定位验证码输入框失败: %s", exc)
        return False


def _fill_code_input(page, code: str) -> bool:
    """向已标记的验证码输入框写入验证码，并用原生 setter 兜底校验。"""
    ele = safe_ele(page, 'css:input[data-accops-rebind-code="1"]', timeout=1.0, retries=1)
    if ele:
        try:
            safe_input(ele, code, page=page, clear_first=True)
        except CancelledError:
            raise
        except Exception as exc:
            check_active_cancel()
            logger.debug("[rebind-2fa] 输入验证码失败: %s", exc)
    if not hasattr(page, "run_js"):
        return bool(ele)
    verify_js = (
        "return (() => { const el = document.querySelector('input[data-accops-rebind-code=\"1\"]'); "
        "if (!el) return false; const target = " + json.dumps(code) + "; "
        "if (el.value !== target) { el.focus(); "
        "const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value'); "
        "if (proto && proto.set) { proto.set.call(el, target); } else { el.value = target; } "
        "el.dispatchEvent(new Event('input', { bubbles: true })); "
        "el.dispatchEvent(new Event('change', { bubbles: true })); } "
        "el.dispatchEvent(new Event('blur', { bubbles: true })); "
        "return el.value === target; })()"
    )
    try:
        return bool(page.run_js(verify_js))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[rebind-2fa] 校验验证码输入失败: %s", exc)
        return bool(ele)


def _read_screen(page) -> dict:
    """读取当前页面 URL / 正文 / 弹窗文本与规范化文本，供状态机使用。"""
    url, html, text = _page_text_snapshot(page)
    url_l = (url or "").casefold()
    host, path = _url_host_path(url_l)
    dialog = _read_dialog(page)
    dialog_text = str(dialog.get("text") or "") if dialog.get("has_dialog") else ""
    body_text = text or ""
    combined_text = dialog_text if len(dialog_text.strip()) > 20 else body_text
    combined_l = (body_text + "\n" + dialog_text).casefold()
    return {
        "url": url or "",
        "html": html or "",
        "text": body_text,
        "host": host,
        "path": path,
        "url_l": url_l,
        "has_dialog": bool(dialog.get("has_dialog")),
        "dialog_text": dialog_text,
        "combined_text": combined_text,
        "combined_l": combined_l,
    }


# ---------------------------------------------------------------------------
# 登录 / 重验证状态机：直到处于 myaccount 安全设置页或 Authenticator 页
# ---------------------------------------------------------------------------


def _ensure_ready_for_rebind(
    page,
    *,
    email: str,
    current_password: str,
    totp_secret: str,
    recovery_email: str,
    tracker: StepTracker,
    cancel_token=None,
    timeout: float = 45.0,
    resume_action: str = _REBIND_RESUME_ACTION,
    task_label: str = "换绑 2FA",
    ready_path_prefixes: tuple[str, ...] = (),
) -> AutomationResult | None:
    """导航并完成必要的登录/重验证，直到处于 security / authenticator 页面。"""
    # 浏览器刚启动时通常停在 chrome://newtab/ 或 about:blank。先主动打开
    # Google 安全设置页，再启动超时计时；否则状态机只认识
    # myaccount / accounts.google.com，会在空白页上空等到超时。
    start_url, _, _ = _page_text_snapshot(page)
    start_host, _ = _url_host_path((start_url or "").casefold())
    if start_host not in ("myaccount.google.com", "accounts.google.com"):
        tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
        safe_navigate(page, with_google_hl(GOOGLE_SECURITY_URL), timeout=30.0, min_wait=1.5)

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
    manual_blocker_code = ""
    captcha_solve_attempted = False

    while time.monotonic() < deadline:
        if cancel_token:
            cancel_token.check()
        check_active_cancel()

        url, html, text = _page_text_snapshot(page)
        url_l = (url or "").casefold()
        host, path = _url_host_path(url_l)

        # 0. 导航后仍停在新标签页 / 其他站点：重试几次，避免空等到超时。
        if host not in ("myaccount.google.com", "accounts.google.com"):
            now = time.monotonic()
            if nav_retries >= 3:
                clean_url = _sanitize_url_for_display(url)
                return tracker.result(
                    False,
                    f"无法打开 Google 安全设置页（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 检查网络或浏览器",
                    step="navigate",
                    extra={
                        "needs_manual": True,
                        "current_url": clean_url,
                        "resume_action": resume_action,
                    },
                    error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                )
            nav_retries += 1
            manual_blocker_since = None
            tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
            remaining = max(5.0, min(30.0, deadline - now))
            safe_navigate(
                page,
                with_google_hl(GOOGLE_SECURITY_URL),
                timeout=remaining,
                min_wait=1.5,
            )
            continue

        # 1. 目标页（myaccount.google.com）
        if host == "myaccount.google.com":
            if _is_authenticator_path(path):
                tracker.step("到达 Authenticator 设置页", "ok", "已打开 Authenticator app 页面")
                return None
            if _is_security_path(path):
                tracker.step("到达 Google 安全设置页", "ok", "已打开 Security & sign-in 页面")
                return None
            if any(
                path == prefix.rstrip("/") or path.startswith(f"{prefix.rstrip('/')}/")
                for prefix in ready_path_prefixes
            ):
                tracker.step("到达 Google 目标页面", "ok", f"已打开 {path}")
                return None
            if path == "/intro" or path.startswith("/intro/") or "account/about" in path:
                pass  # 交给冷登录处理
            elif _is_myaccount_interstitial_url(url_l):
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
            elif nav_retries < 3:
                nav_retries += 1
                manual_blocker_since = None
                tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
                safe_navigate(page, with_google_hl(GOOGLE_SECURITY_URL), min_wait=1.5)
                continue

        # 2. 冷登录态：先完成登录，再回到安全设置页
        if _is_cold_login_page(url, html, text, email):
            if tried_login:
                clean_url = _sanitize_url_for_display(url)
                return tracker.result(
                    False,
                    f"登录态未能进入 Google 安全设置页（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 检查",
                    step="login",
                    extra={
                        "needs_manual": True,
                        "current_url": clean_url,
                        "resume_action": resume_action,
                    },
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
                extra = {
                    "needs_manual": outcome.needs_manual,
                    "current_url": outcome.url,
                    "reason_code": outcome.error_code,
                }
                if outcome.needs_manual or outcome.error_code in (
                    "captcha_required",
                    "manual_verification_required",
                ):
                    extra["resume_action"] = resume_action
                return tracker.result(
                    False,
                    outcome.reason or f"Google 登录失败，无法继续{task_label}",
                    step=outcome.step or "login",
                    extra=extra,
                    error_code=_LOGIN_ERROR_CODE_MAP.get(outcome.error_code),
                )
            tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
            safe_navigate(page, with_google_hl(GOOGLE_SECURITY_URL), min_wait=1.5)
            # 冷登录（邮箱 + 密码 + 2FA + 登录后引导页）可能用完整段 timeout 预算。
            # 登录已经成功，回到安全设置页这一跳必须拿到独立预算，否则会在
            # while 条件处直接退出并误报“等待进入 Google 安全设置页超时”。
            deadline = max(deadline, time.monotonic() + 30.0)
            continue

        # 3. accounts.google.com 重验证挑战
        if _is_accounts_google_url(url_l):
            text_l = (text or "").casefold()
            is_totp_page = _is_totp_challenge_page(page, url_l, text_l)

            if is_totp_page:
                totp_error_visible = last_totp_at > 0 and _contains_any(text_l, _WRONG_CODE_MARKERS)
                if totp_error_visible and time.monotonic() - last_totp_at < 2.5:
                    _sleep_cancellable(0.4, cancel_token)
                    continue
                if totp_error_visible:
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
                        "身份重验证 2FA 验证码校验失败，请核对账号 2FA 密钥或容器系统时间，也可打开远程桌面 (noVNC) 手动验证后继续",
                        step="totp",
                        extra={
                            "needs_manual": True,
                            "current_url": _sanitize_url_for_display(url),
                            "resume_action": resume_action,
                        },
                        error_code=ErrorCode.INVALID_CREDENTIALS,
                    )
                if has_totp:
                    if time.monotonic() - last_totp_at >= 10:
                        if enter_totp(page, totp_secret, timeout=3):
                            last_totp_at = time.monotonic()
                            manual_blocker_since = None
                            tracker.step("身份重验证 (2FA)", "ok", "已提交 Google Authenticator 验证码")
                            continue
                    _sleep_cancellable(0.4, cancel_token)
                    continue
                if (
                    current_password
                    and more_ways_attempts < 3
                    and (url_l != last_more_ways_url or time.monotonic() - last_more_ways_at >= 3.5)
                ):
                    if click_try_another_way(page, allow_on_non_switchable=True):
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
                    extra={
                        "needs_manual": True,
                        "current_url": _sanitize_url_for_display(url),
                        "resume_action": resume_action,
                    },
                    error_code=ErrorCode.INVALID_CREDENTIALS,
                )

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
                        task_label=task_label,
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
                extra = {
                    "needs_manual": diagnosed.needs_manual,
                    "current_url": diagnosed.url,
                    "reason_code": diagnosed.error_code,
                }
                if diagnosed.needs_manual or diagnosed.error_code == "captcha_required":
                    extra["resume_action"] = resume_action
                return tracker.result(
                    False,
                    diagnosed.reason,
                    step=diagnosed.step or "reauth",
                    extra=extra,
                    error_code=_LOGIN_ERROR_CODE_MAP.get(diagnosed.error_code),
                )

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
                            "resume_action": resume_action,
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
                        if enter_totp(page, totp_secret, timeout=3):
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
                    if click_try_another_way(page, allow_on_non_switchable=True):
                        more_ways_attempts += 1
                        last_more_ways_at = time.monotonic()
                        last_more_ways_url = url_l
                        selection_more_ways_urls.add(url_l)
                        manual_blocker_since = None
                        tracker.step("切换验证方式", "info", "当前列表未显示可用方式，继续点击 Try another way")
                        continue

            has_reauth_pwd = bool(
                safe_ele(
                    page,
                    'css:input[name="Passwd"], input[type="password"]',
                    timeout=0.2,
                    retries=1,
                )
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
                        if click_try_another_way(page, allow_on_non_switchable=True):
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
                        extra={
                            "needs_manual": True,
                            "current_url": _sanitize_url_for_display(url),
                            "resume_action": resume_action,
                        },
                        error_code=ErrorCode.INVALID_CREDENTIALS,
                    )

            if "confirmidentifier" in url_l and _click_confirm_identifier_next(page):
                manual_blocker_since = None
                tracker.step("确认重验证账号", "info", "已点击下一步")
                continue

            if "speedbump/" in url_l:
                skipped = _click_login_skip(page)
                if skipped:
                    manual_blocker_since = None
                    tracker.step("跳过引导页", "info", skipped)
                    wait_page_stable(page, timeout=8)
                    continue

            if (
                is_switchable_challenge_url(url_l)
                and (has_totp or current_password)
                and more_ways_attempts < 3
                and (url_l != last_more_ways_url or time.monotonic() - last_more_ways_at >= 3.5)
            ):
                if click_try_another_way(page, allow_on_non_switchable=True):
                    more_ways_attempts += 1
                    last_more_ways_at = time.monotonic()
                    last_more_ways_url = url_l
                    manual_blocker_since = None
                    tracker.step("切换验证方式", "info", "检测到非 2FA 二次验证，已点击 Try another way")
                    continue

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
                _sleep_cancellable(0.4, cancel_token)
                continue
            if diagnosed is not None:
                if manual_blocker_since is None or manual_blocker_code != diagnosed.error_code:
                    manual_blocker_since = now
                    manual_blocker_code = diagnosed.error_code
                elif now - manual_blocker_since >= 2.4:
                    extra = {
                        "needs_manual": diagnosed.needs_manual,
                        "current_url": diagnosed.url,
                        "reason_code": diagnosed.error_code,
                    }
                    if diagnosed.needs_manual or diagnosed.error_code == "captcha_required":
                        extra["resume_action"] = resume_action
                    return tracker.result(
                        False,
                        diagnosed.reason,
                        step=diagnosed.step or "reauth",
                        extra=extra,
                        error_code=_LOGIN_ERROR_CODE_MAP.get(diagnosed.error_code),
                    )
            else:
                manual_blocker_since = None
                manual_blocker_code = ""

        _sleep_cancellable(0.4, cancel_token)

    url, _, _ = _page_text_snapshot(page)
    clean_url = _sanitize_url_for_display(url)
    return tracker.result(
        False,
        f"等待进入 Google 安全设置页超时（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 查看",
        step="reauth",
        extra={
            "needs_manual": True,
            "current_url": clean_url,
            "resume_action": resume_action,
        },
        error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    )


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------


def rebind_totp_sync(
    page,
    email: str,
    current_password: str,
    old_totp_secret: str,
    recovery_email: str = "",
    account_id: int | None = None,
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """执行 Google Authenticator 2FA 换绑，仅返回执行结果（落库由调用方完成）。"""
    tracker = StepTracker("rebind-2fa", on_step)
    old_norm = normalize_totp_key(old_totp_secret)
    if not is_valid_totp_key(old_norm):
        tracker.step("校验账号 2FA 密钥", "fail", "账号未配置有效的 2FA 密钥")
        return tracker.result(False, "账号未配置有效的 2FA 密钥，无法换绑", step="validate")

    def _manual_result(message: str, step: str, url: str, error_code: ErrorCode = ErrorCode.MANUAL_VERIFICATION_REQUIRED):
        clean_url = _sanitize_url_for_display(url)
        return tracker.result(
            False,
            message,
            step=step,
            extra={
                "needs_manual": True,
                "current_url": clean_url,
                "resume_action": _REBIND_RESUME_ACTION,
            },
            error_code=error_code,
        )

    try:
        if cancel_token:
            cancel_token.check()
        check_active_cancel()

        ready = _ensure_ready_for_rebind(
            page,
            email=email,
            current_password=current_password,
            totp_secret=old_norm,
            recovery_email=recovery_email,
            tracker=tracker,
            cancel_token=cancel_token,
        )
        if ready is not None:
            return ready

        new_secret = ""
        phase = "entry"  # entry -> handle_key -> await_code -> verify -> confirm
        same_key_retry_done = False
        last_action_at = 0.0
        handle_key_deadline = 0.0
        await_code_deadline = 0.0
        verify_deadline = 0.0
        confirm_deadline = 0.0
        submitted_at = 0.0
        wrong_code_attempts = 0
        last_error = ""
        error_since: float | None = None
        success_since: float | None = None
        last_submitted_code = ""

        overall_deadline = time.monotonic() + 150.0
        while time.monotonic() < overall_deadline:
            if cancel_token:
                cancel_token.check()
            check_active_cancel()

            screen = _read_screen(page)
            url = screen["url"]
            host = screen["host"]
            path = screen["path"]
            combined_l = screen["combined_l"]
            now = time.monotonic()

            # 中途被重定向去 accounts.google.com（重验证/人机验证）
            if host == "accounts.google.com":
                if selection_without_authenticator(page, screen["url"], screen["text"]):
                    return tracker.result(
                        False,
                        ABANDONED_STOP_MESSAGE,
                        step="rebind_2fa",
                        extra={
                            "needs_manual": False,
                            "current_url": _sanitize_url_for_display(screen["url"]),
                        },
                        error_code=ErrorCode.ACCOUNT_ABANDONED,
                    )
                abandoned = diagnose_google_login_state(
                    screen["url"],
                    screen["html"],
                    screen["text"],
                    has_totp=bool(old_norm),
                    phase="rebind_2fa",
                )
                if abandoned is not None and abandoned.error_code == "account_abandoned":
                    return tracker.result(
                        False,
                        abandoned.reason,
                        step=abandoned.step or "rebind_2fa",
                        extra={"needs_manual": False, "current_url": abandoned.url},
                        error_code=ErrorCode.ACCOUNT_ABANDONED,
                    )
                if screen["has_dialog"] is False and _contains_any(combined_l, ("recaptcha", "captcha")):
                    if solve_recaptcha_if_enabled(
                        page,
                        task_label="换绑 2FA",
                        on_step=tracker.step,
                        cancel_token=cancel_token,
                    ):
                        wait_page_stable(page, timeout=5)
                        _sleep_cancellable(0.3, cancel_token)
                        continue
                    return _manual_result(
                        "换绑 2FA 过程中触发 Google 人机验证，请在远程桌面完成验证后点击「继续换绑 2FA」",
                        "recaptcha",
                        url,
                        error_code=ErrorCode.CAPTCHA_REQUIRED,
                    )
                redo = _ensure_ready_for_rebind(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=old_norm,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                    timeout=40.0,
                )
                if redo is not None:
                    return redo
                if phase in ("verify", "confirm", "await_code"):
                    phase = "entry"
                    success_since = None
                continue

            if host != "myaccount.google.com":
                if phase in ("entry",):
                    _sleep_cancellable(0.4, cancel_token)
                    continue
                return _manual_result(
                    f"换绑 2FA 过程中页面跳转到非 Google 账号页面（{_sanitize_url_for_display(url) or '未知'}），本地旧密钥未改动，请打开远程桌面检查",
                    "navigate",
                    url,
                )

            # ---------------- entry: 走到 Authenticator → Change → Can't scan it? ----------------
            if phase == "entry":
                if _mark_code_input(page):
                    pending = _load_pending_new_secret(email, account_id, old_norm)
                    if pending:
                        new_secret = pending
                        tracker.step("续接 2FA 换绑验证", "info", "已恢复待确认的新密钥，继续提交验证码")
                        phase = "verify"
                        verify_deadline = now + 20.0
                        continue
                    return _manual_result(
                        "当前页面停在 6 位验证码输入框，但进程内没有待确认的新密钥；请在远程桌面关闭弹窗后重新点击「换绑 2FA」",
                        "locate",
                        url,
                    )

                setup_key = _extract_setup_key(screen["combined_text"])
                if setup_key:
                    phase = "handle_key"
                    handle_key_deadline = now + 12.0
                    continue

                if now - last_action_at < ACTION_RATE_LIMIT_SECONDS:
                    _sleep_cancellable(0.3, cancel_token)
                    continue

                if _is_security_path(path):
                    last_action_at = now
                    tracker.step("进入 Authenticator 设置", "info", "点击 Security & sign-in 的 Authenticator 入口")
                    if _click_authenticator_entry(page):
                        wait_page_stable(page, timeout=10)
                        continue
                elif _is_authenticator_path(path):
                    last_action_at = now
                    if _contains_any(combined_l, ("can't scan", "can’t scan", "scan a qr code", "scan the qr", "无法扫描", "無法掃描", "スキャン")):
                        if _click_button(page, _CANT_SCAN_LABELS):
                            tracker.step("显示 2FA 设置密钥", "info", "点击 Can't scan it? 显示 setup key")
                            wait_page_stable(page, timeout=6)
                            continue
                    if _click_button(page, _CHANGE_APP_LABELS):
                        tracker.step("打开更换身份验证器弹窗", "info", "点击 Change authenticator app")
                        wait_page_stable(page, timeout=6)
                        continue
                    # 两步验证总览页：再尝试点击 Authenticator 入口
                    if _click_authenticator_entry(page):
                        wait_page_stable(page, timeout=8)
                        continue
                else:
                    last_action_at = now
                    tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
                    safe_navigate(page, with_google_hl(GOOGLE_SECURITY_URL), min_wait=1.5)
                    continue
                _sleep_cancellable(0.4, cancel_token)
                continue

            # ---------------- handle_key: 读取 setup key / 与旧密钥比较 / 点 Next ----------------
            if phase == "handle_key":
                key = _extract_setup_key(screen["combined_text"])
                if not key:
                    if now > handle_key_deadline:
                        return _manual_result(
                            "未能从 Google 页面读取到新的 2FA 设置密钥，本地旧密钥未改动；请打开远程桌面检查页面",
                            "read_setup_key",
                            url,
                        )
                    _sleep_cancellable(0.3, cancel_token)
                    continue
                if not is_valid_totp_key(key):
                    return tracker.result(
                        False,
                        "从 Google 页面读取到的 2FA 设置密钥格式无效，未改动本地密钥",
                        step="read_setup_key",
                    )
                if key == old_norm:
                    if not same_key_retry_done:
                        same_key_retry_done = True
                        tracker.step("校验新 2FA 密钥", "info", "Google 返回的密钥与旧密钥相同，关闭弹窗后重试一次")
                        _clear_pending_new_secret(email, account_id, old_norm)
                        if _click_button(page, _CANCEL_LABELS):
                            wait_page_stable(page, timeout=6)
                        phase = "entry"
                        last_action_at = 0.0
                        continue
                    _clear_pending_new_secret(email, account_id, old_norm)
                    return tracker.result(
                        False,
                        "Google 返回的新 2FA 密钥与当前密钥相同，已取消换绑，本地旧密钥未改动",
                        step="validate_new_key",
                    )
                new_secret = key
                _store_pending_new_secret(email, account_id, old_norm, new_secret)
                tracker.step("读取新 2FA 密钥", "ok", "已从 Google 页面读取新的 setup key（内容已脱敏）")
                if _click_button(page, _NEXT_LABELS, exclude=_BACK_EXCLUDES):
                    tracker.step("提交 2FA 设置密钥", "ok", "已点击 Next，等待输入 6 位验证码")
                    wait_page_stable(page, timeout=6)
                    phase = "await_code"
                    await_code_deadline = time.monotonic() + 15.0
                    continue
                phase = "await_code"
                await_code_deadline = time.monotonic() + 15.0
                continue

            # ---------------- await_code: 等 6 位验证码输入框出现 ----------------
            if phase == "await_code":
                if _mark_code_input(page):
                    phase = "verify"
                    verify_deadline = now + 20.0
                    continue
                if _extract_setup_key(screen["combined_text"]):
                    if now - last_action_at >= ACTION_RATE_LIMIT_SECONDS:
                        last_action_at = now
                        if _click_button(page, _NEXT_LABELS, exclude=_BACK_EXCLUDES):
                            tracker.step("提交 2FA 设置密钥", "ok", "已点击 Next，等待输入 6 位验证码")
                            wait_page_stable(page, timeout=6)
                    _sleep_cancellable(0.3, cancel_token)
                    continue
                err_kind, err_msg = _match_rebind_error(combined_l)
                if err_kind:
                    _clear_pending_new_secret(email, account_id, old_norm)
                    return tracker.result(
                        False,
                        f"{err_msg}，本地旧密钥未改动，请重试",
                        step="setup_key",
                        extra={"needs_manual": False, "current_url": _sanitize_url_for_display(url)},
                    )
                if now > await_code_deadline:
                    return _manual_result(
                        "未等到 6 位验证码输入框，请打开远程桌面检查页面后点击「继续换绑 2FA」",
                        "await_code",
                        url,
                    )
                _sleep_cancellable(0.3, cancel_token)
                continue

            # ---------------- verify: 生成并提交新密钥的 TOTP ----------------
            if phase == "verify":
                if not new_secret:
                    new_secret = _load_pending_new_secret(email, account_id, old_norm)
                if not new_secret:
                    return tracker.result(
                        False,
                        "缺少待确认的新 2FA 密钥，无法提交验证码，本地旧密钥未改动",
                        step="verify_totp",
                    )
                if not _mark_code_input(page):
                    if now > verify_deadline:
                        return _manual_result(
                            "验证码输入框已消失，请打开远程桌面检查页面", "verify_totp", url,
                        )
                    phase = "entry"
                    continue

                try:
                    avoid = [last_submitted_code] if last_submitted_code else []
                    code = claim_totp_code(new_secret, avoid_codes=avoid)
                except CancelledError:
                    raise
                except Exception as exc:
                    check_active_cancel()
                    return tracker.result(
                        False,
                        f"生成新密钥的 TOTP 验证码失败: {exc}",
                        step="verify_totp",
                    )

                filled = _fill_code_input(page, code)
                if not filled:
                    release_totp_code(new_secret, code)
                    return _manual_result(
                        "填写 6 位验证码输入框失败，本地旧密钥未改动，请打开远程桌面检查页面",
                        "verify_totp",
                        url,
                    )
                if not _click_button(page, _VERIFY_LABELS, exclude=_BACK_EXCLUDES):
                    release_totp_code(new_secret, code)
                    return _manual_result(
                        "未找到可用的 Verify 按钮，本地旧密钥未改动，请打开远程桌面检查页面",
                        "verify_totp",
                        url,
                    )
                last_submitted_code = code
                submitted_at = time.monotonic()
                error_since = None
                success_since = None
                tracker.step("提交换绑 2FA 验证码", "ok", "已点击 Verify，等待 Google 确认结果")
                phase = "confirm"
                confirm_deadline = submitted_at + 25.0
                continue

            # ---------------- confirm: 严格确认 Google 结果 ----------------
            if phase == "confirm":
                if now - submitted_at < POST_SUBMIT_SETTLE_SECONDS:
                    _sleep_cancellable(0.3, cancel_token)
                    continue

                code_input_still_visible = _mark_code_input(page)
                success_marker = _contains_any(combined_l, _SUCCESS_MARKERS)
                back_on_settings = (
                    not code_input_still_visible
                    and (_is_authenticator_path(path) or _is_security_path(path))
                    and not screen["has_dialog"]
                )
                # Google 的 SPA 在验证码成功并关闭弹窗后，页面正文里有时仍保留上一轮
                # "Wrong code" 的旧提示。必须先确认"验证码框已消失且已经离开验证弹窗"，
                # 再判断成功；不能先匹配全页错误文案，否则会把真实成功判成失败并丢掉
                # setup key，导致 Google 已切到新密钥而本地数据库仍是旧密钥。
                success_evidence = not code_input_still_visible and (
                    success_marker or back_on_settings
                )
                if success_evidence:
                    if success_since is None:
                        success_since = now
                    elif now - success_since >= SUCCESS_STABILITY_SECONDS:
                        _clear_pending_new_secret(email, account_id, old_norm)
                        result = tracker.result(
                            True,
                            f"换绑 2FA 成功: {email}（Google 已确认，本地 2FA 密钥将在落库时更新）",
                            step="verify_totp",
                            extra={"email": email},
                        )
                        # 仅进程内传递，绝不由 to_dict / WS payload 序列化
                        result.private["new_totp_secret"] = new_secret
                        return result
                    _sleep_cancellable(0.3, cancel_token)
                    continue
                else:
                    success_since = None

                # 只有验证码弹窗 / 输入框仍在时，错误提示才属于本次提交；成功页面残留的
                # 历史错误文案不参与失败判定。
                err_kind, err_msg = _match_rebind_error(combined_l) if code_input_still_visible else ("", "")
                if err_kind:
                    is_code_retry = err_kind == "wrong_code" and wrong_code_attempts < 1
                    if is_code_retry:
                        wrong_code_attempts += 1
                        tracker.step("2FA 验证码校验失败", "info", "等待下一个 TOTP 周期，改用新验证码重试一次")
                        phase = "verify"
                        verify_deadline = time.monotonic() + 20.0
                        success_since = None
                        continue
                    if error_since is None:
                        error_since = now
                        last_error = err_msg
                    elif now - error_since >= ERROR_STABILITY_SECONDS:
                        _clear_pending_new_secret(email, account_id, old_norm)
                        return tracker.result(
                            False,
                            f"{last_error}，换绑未完成，本地旧密钥未改动",
                            step="verify_totp",
                            extra={"needs_manual": False, "current_url": _sanitize_url_for_display(url)},
                        )
                    _sleep_cancellable(0.3, cancel_token)
                    continue
                error_since = None

                if now > confirm_deadline:
                    return _manual_result(
                        "提交换绑验证码后未确认 Google 明确成功，本地旧密钥未改动；请打开远程桌面检查页面后点击「继续换绑 2FA」",
                        "verify_totp",
                        url,
                    )
                _sleep_cancellable(0.35, cancel_token)
                continue

            _sleep_cancellable(0.35, cancel_token)

        return _manual_result(
            "换绑 2FA 流程超时，本地旧密钥未改动；请打开远程桌面检查页面后点击「继续换绑 2FA」",
            "timeout",
            "",
        )
    except CancelledError:
        _clear_pending_new_secret(email, account_id, old_norm)
        raise
    except Exception:
        # 异常时同样保留 pending cache 的 TTL 语义：人工验证后可续跑，但不在此处落库
        raise
