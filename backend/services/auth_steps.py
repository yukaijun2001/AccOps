"""共享的 Google 认证步骤 - 密码输入 / 切换验证方式 / TOTP (2FA) 验证

browser.py (login_sync, handle_reauth_sync) 和 oauth.py (_handle_password, _handle_totp)
中的密码/TOTP 输入逻辑高度重复, 提取到此模块统一维护。
"""

import json
import logging
import time

from core.constants import (
    SEL_PASSWORD_INPUT,
    SEL_PASSWORD_NEXT,
    SEL_TOTP_INPUT,
    SEL_TOTP_NEXT,
)
from services.cancellation import (
    CancelledError,
    check_active_cancel,
    sleep_active_cancel,
)
from services.page_wait import (
    safe_click,
    safe_ele,
    safe_input,
    safe_url,
    wait_page_stable,
)
from services.totp_guard import claim_totp_code, release_totp_code

logger = logging.getLogger(__name__)

# 可在拥有 TOTP 密钥时通过 "Try another way" 切换至 Google Authenticator 的非 TOTP 二验路径
_SWITCHABLE_CHALLENGE_MARKERS = (
    "challenge/dp",    # Device Prompt (手机/YouTube App 推送点击数字确认)
    "challenge/az",    # Android/Device Prompt
    "challenge/pk",    # Passkey
    "challenge/sk",    # Security Key
    "challenge/ipp",   # SMS / 语音二次验证
    "challenge/sms",   # SMS 短信验证
    "challenge/iap",   # 手机号验证
    "challenge/bc",    # 8 位备用码
    "challenge/ootp",  # 离线 10 位安全码（非 Authenticator 6 位 TOTP）
    "challenge/kpe",   # 备用邮箱确认
    "challenge/kpp",   # 备用手机号确认
    "challenge/ipe",   # 邮箱验证码
)

# 绝对不可自动点击 "Try another way" 的挑战路径（已在 TOTP / 密码 / 人机验证页）
_NON_SWITCHABLE_CHALLENGE_MARKERS = (
    "challenge/totp",
    "challenge/pwd",
    "challenge/recaptcha",
    "challenge/captcha",
)

_CAPTCHA_CHALLENGE_MARKERS = (
    "challenge/recaptcha",
    "challenge/captcha",
)

# 多语言 "Try another way / More ways to verify" 按钮文案（小写）
_TRY_ANOTHER_WAY_LABELS = (
    "try another way",
    "more ways to verify",
    "use another way",
    "use another method",
    "试试其他方式",
    "尝试其他方式",
    "嘗試其他方式",
    "其他验证方式",
    "其他驗證方式",
    "改用其他方式",
    "使用其他方式",
    "换一种方式",
    "換一種方式",
    "別の方法を試す",
    "他の確認方法",
    "다른 방법 시도",
    "다른 인증 방법",
    "essayer une autre méthode",
    "autre méthode",
    "probar otra manera",
    "otras formas de verificar",
    "andere option wählen",
    "weitere möglichkeiten",
    "tentar de outro jeito",
    "outras formas de verificar",
    "thử cách khác",
    "cách xác minh khác",
    "другой способ",
    "başka bir yöntem dene",
    "coba cara lain",
    "ลองวิธีอื่น",
)

# 多语言 Google Authenticator (2FA) 选项匹配词（小写）
_AUTHENTICATOR_OPTION_LABELS = (
    "google authenticator",
    "authenticator app",
    "authenticator",
    "身份验证器",
    "身份驗證器",
    "验证器应用",
    "驗證器應用程式",
    "验证器",
    "驗證器",
    "google 認証システム",
    "認証システム",
    "認証アプリ",
    "google otp",
    "인증 앱",
    "autenticador",
    "authentificateur",
    "trình xác thực",
    "аутентификатор",
    "kimlik doğrulayıcı",
    "pengautentikasi",
    "แอป google authenticator",
)

# 在 challenge/selection 中明确不属于 Authenticator 的干扰项文案（小写）
_NON_AUTHENTICATOR_EXCLUSIONS = (
    "even if it's offline",
    "even if it’s offline",
    "one-time security code",
    "use your phone",
    "phone or tablet",
    "text message",
    "sms",
    "phone number",
    "use your passkey",
    "security key",
    "tap yes on your phone",
    "backup code",
    "recovery email",
    "备用码",
    "備用碼",
    "通行密钥",
    "密碼金鑰",
    "手机",
    "手機",
    "短信",
    "簡訊",
    "备用邮箱",
)


def _safe_url_folded(page) -> str:
    """安全获取小写页面 URL，异常时返回空串。"""
    check_active_cancel()
    try:
        return (safe_url(page) or "").casefold()
    except CancelledError:
        raise
    except Exception:
        return ""


def is_selection_challenge_url(url: str) -> bool:
    """判断 URL 是否为 Google 验证方式选择页 (challenge/selection 或 challenge/choose)。"""
    folded = (url or "").casefold()
    return "challenge/selection" in folded or "challenge/choose" in folded


def _text_has_any(text: str, labels: tuple[str, ...]) -> bool:
    folded = (text or "").casefold()
    return any(label.casefold() in folded for label in labels)


def _inspect_selection_dom(page) -> dict | None:
    """读取验证方式选择页的可见 DOM，返回语言无关的选项特征。"""
    if not hasattr(page, "run_js"):
        return None
    auth_labels = json.dumps(list(_AUTHENTICATOR_OPTION_LABELS), ensure_ascii=False)
    more_labels = json.dumps(list(_TRY_ANOTHER_WAY_LABELS), ensure_ascii=False)
    non_auth_labels = json.dumps(list(_NON_AUTHENTICATOR_EXCLUSIONS), ensure_ascii=False)
    js = r"""
    return (function(authLabels, moreLabels, nonAuthLabels) {
      var norm = function(s) {
        return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
      };
      var isVisible = function(el) {
        if (!el || el.disabled) return false;
        if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return false;
        if (el.closest && el.closest('[aria-disabled="true"]')) return false;
        if (el.closest && el.closest('[aria-hidden="true"]')) return false;
        var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0')) {
          return false;
        }
        var rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(rect && rect.width > 0 && rect.height > 0);
      };
      var containsAny = function(text, labels) {
        for (var i = 0; i < labels.length; i++) {
          if (text.indexOf(labels[i]) !== -1) return true;
        }
        return false;
      };
      var challengeNodes = Array.from(
        document.querySelectorAll('[data-challengetype]')
      ).filter(isVisible);
      var type6Nodes = challengeNodes.filter(function(el) {
        return String(el.getAttribute('data-challengetype') || '') === '6';
      });
      var moreNodes = Array.from(
        document.querySelectorAll('button, a, [role="button"], [role="link"]')
      ).filter(function(el) {
        if (!isVisible(el)) return false;
        var txt = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
        return txt.length > 0 && txt.length <= 120 && containsAny(txt, moreLabels);
      });
      var optionNodes = Array.from(
        document.querySelectorAll(
          'li, [data-challengetype], [role="link"], [role="button"], button'
        )
      ).filter(function(el) {
        if (!isVisible(el)) return false;
        if (el.querySelectorAll && el.querySelectorAll('[data-challengetype], li').length > 1) {
          return false;
        }
        var txt = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
        return txt.length > 0 && txt.length <= 180;
      });
      var authByText = optionNodes.some(function(el) {
        var txt = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
        if (!containsAny(txt, authLabels)) return false;
        return !containsAny(txt, nonAuthLabels);
      });
      var nonAuthByText = optionNodes.filter(function(el) {
        var txt = norm(el.innerText || el.textContent || el.getAttribute('aria-label') || '');
        return containsAny(txt, nonAuthLabels);
      });
      var nonAuthByAttr = challengeNodes.filter(function(el) {
        return String(el.getAttribute('data-challengetype') || '') !== '6';
      });
      return JSON.stringify({
        ready: document.readyState === 'complete',
        busy: Boolean(document.querySelector('[aria-busy="true"]')),
        authenticator: type6Nodes.length > 0 || authByText,
        more_ways: moreNodes.length > 0,
        challenge_options: challengeNodes.length,
        non_auth_options: Math.max(nonAuthByAttr.length, nonAuthByText.length)
      });
    })(__ACC_AUTH_LABELS__, __ACC_MORE_LABELS__, __ACC_NON_AUTH_LABELS__);
    """.replace("__ACC_AUTH_LABELS__", auth_labels).replace(
        "__ACC_MORE_LABELS__", more_labels
    ).replace("__ACC_NON_AUTH_LABELS__", non_auth_labels)
    try:
        raw = page.run_js(js)
        data = json.loads(raw) if isinstance(raw, str) else raw
        return data if isinstance(data, dict) else None
    except CancelledError:
        raise
    except Exception as exc:
        logger.debug("[auth_steps] inspect selection options js error: %s", exc)
        return None


def text_indicates_selection_without_authenticator(url: str, text: str) -> bool:
    """仅凭可见文本判断选择页是否只剩非 2FA 方式，且没有展开入口。"""
    if not is_selection_challenge_url(url):
        return False
    haystack = (text or "").casefold()
    if not haystack:
        return False
    has_authenticator = _text_has_any(
        haystack,
        _AUTHENTICATOR_OPTION_LABELS,
    ) or 'data-challengetype="6"' in haystack or "data-challengetype='6'" in haystack
    if has_authenticator or _text_has_any(haystack, _TRY_ANOTHER_WAY_LABELS):
        return False
    return _text_has_any(haystack, _NON_AUTHENTICATOR_EXCLUSIONS)


def selection_without_authenticator(
    page,
    url: str,
    text: str = "",
    *,
    expanded: bool = False,
) -> bool:
    """判断验证方式选择页是否已确定没有 Authenticator/TOTP。

    ``expanded=True`` 表示调用方已经点过页面上的所有切换入口。此时即使
    “Try another way” 仍可见，只要页面始终没有 Authenticator，也视为无 2FA。
    """
    if not is_selection_challenge_url(url):
        return False
    try:
        page_text = text or str(page.run_js("return document.body ? document.body.innerText : ''") or "")
    except CancelledError:
        raise
    except Exception:
        page_text = text or ""

    dom = _inspect_selection_dom(page)
    if dom is not None:
        if not dom.get("ready", True) or dom.get("busy"):
            return False
        if dom.get("authenticator") or _text_has_any(page_text, _AUTHENTICATOR_OPTION_LABELS):
            return False
        if (
            not expanded
            and (
                dom.get("more_ways")
                or _text_has_any(page_text, _TRY_ANOTHER_WAY_LABELS)
            )
        ):
            return False
        if int(dom.get("challenge_options") or 0) > 0 and int(dom.get("non_auth_options") or 0) > 0:
            return True

    haystack = page_text.casefold()
    has_authenticator = _text_has_any(haystack, _AUTHENTICATOR_OPTION_LABELS)
    if has_authenticator:
        return False
    if not expanded and _text_has_any(haystack, _TRY_ANOTHER_WAY_LABELS):
        return False
    return _text_has_any(haystack, _NON_AUTHENTICATOR_EXCLUSIONS)


def is_switchable_challenge_url(url: str) -> bool:
    """判断 URL 是否为可通过 'Try another way' 切换为 2FA (TOTP) 的非 TOTP 二验页。"""
    folded = (url or "").casefold()
    if "accounts.google." not in folded or "challenge/" not in folded:
        return False
    if is_selection_challenge_url(folded):
        return False
    if any(m in folded for m in _NON_SWITCHABLE_CHALLENGE_MARKERS):
        return False
    return any(m in folded for m in _SWITCHABLE_CHALLENGE_MARKERS)


def is_totp_input_page(page, url: str | None = None) -> bool:
    """判断当前页面是否处于可直接输入 6 位 Google Authenticator (TOTP) 验证码的状态。"""
    folded = (url if url is not None else _safe_url_folded(page)).casefold()
    if any(
        blocked in folded
        for blocked in (
            "challenge/iap",
            "challenge/ipp",
            "challenge/sms",
            "challenge/ootp",
            "challenge/pwd",
            "challenge/recaptcha",
            "challenge/captcha",
            "challenge/dp",
            "challenge/az",
            "challenge/pk",
            "challenge/sk",
            "challenge/bc",
            "challenge/kpe",
            "challenge/kpp",
            "challenge/ipe",
            "challenge/selection",
            "challenge/choose",
        )
    ):
        return False
    if "challenge/totp" in folded:
        return True
    return bool(
        safe_ele(page, SEL_TOTP_INPUT, timeout=0.2)
        or safe_ele(page, 'css:input[name="totpPin"]', timeout=0.2)
        or safe_ele(page, 'css:input[autocomplete="one-time-code"]', timeout=0.2)
    )


def _click_try_another_way_js(page) -> str:
    """用 JS 在可见 DOM 中定位并点击 'Try another way / More ways to verify'。"""
    if not hasattr(page, "run_js"):
        return ""
    labels_json = json.dumps(list(_TRY_ANOTHER_WAY_LABELS), ensure_ascii=False)
    js = r"""
    return (function(labels) {
      var norm = function(s) {
        return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
      };
      var isVisible = function(el) {
        if (!el || el.disabled) return false;
        if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return false;
        if (el.closest && el.closest('[aria-disabled="true"]')) return false;
        if (el.closest && el.closest('[aria-hidden="true"]')) return false;
        var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0')) {
          return false;
        }
        var rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(rect && rect.width > 0 && rect.height > 0);
      };
      var nodes = Array.from(
        document.querySelectorAll('button, a, [role="button"], [role="link"], li[data-challengetype], div[data-challengetype], li')
      ).filter(isVisible);
      var exact = null;
      var partial = null;
      var partialLen = 9999;
      for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (el.querySelectorAll && el.querySelectorAll('[data-challengetype], li').length > 1) {
          continue;
        }
        var txt = norm(el.innerText || el.textContent || (el.getAttribute && el.getAttribute('aria-label')) || '');
        if (!txt || txt.length > 80) continue;
        for (var j = 0; j < labels.length; j++) {
          var kw = labels[j];
          if (txt === kw) {
            exact = { el: el, text: txt };
            break;
          }
          if (txt.indexOf(kw) !== -1 && txt.length < partialLen) {
            partial = { el: el, text: txt };
            partialLen = txt.length;
          }
        }
        if (exact) break;
      }
      var hit = exact || partial;
      if (!hit) return '';
      var inner = hit.el.querySelector && hit.el.querySelector('[role="link"], [role="button"], button, a');
      var target = (inner && isVisible(inner)) ? inner : hit.el;
      if (target.scrollIntoView) {
        target.scrollIntoView({ behavior: 'instant', block: 'center' });
      }
      target.click();
      return hit.text;
    })(__ACC_TRY_ANOTHER_LABELS__);
    """.replace("__ACC_TRY_ANOTHER_LABELS__", labels_json)
    try:
        return str(page.run_js(js) or "").strip()
    except CancelledError:
        raise
    except Exception as exc:
        logger.debug("[auth_steps] click try another way js error: %s", exc)
        return ""


def click_try_another_way(page, *, allow_on_non_switchable: bool = False) -> bool:
    """点击验证页的 'Try another way / More ways to verify' 切换验证方式。

    安全防线：人机验证页永远拒绝点击；默认也在 challenge/totp、challenge/pwd 拒绝点击，
    仅当调用方显式指定 allow_on_non_switchable=True（例如未配 2FA 密钥想从 totp 切回密码）时放行。
    """
    current_url = _safe_url_folded(page)
    if any(m in current_url for m in _CAPTCHA_CHALLENGE_MARKERS):
        return False
    if not allow_on_non_switchable and any(
        m in current_url for m in _NON_SWITCHABLE_CHALLENGE_MARKERS
    ):
        return False

    clicked_label = _click_try_another_way_js(page)
    if clicked_label:
        logger.info("[auth_steps] 已点击切换验证方式按钮: %s (%s)", clicked_label, current_url)
        wait_page_stable(page, timeout=8)
        return True

    for label in (
        "Try another way",
        "More ways to verify",
        "试试其他方式",
        "其他验证方式",
        "改用其他方式",
        "嘗試其他方式",
        "別の方法を試す",
        "다른 방법 시도",
    ):
        ele = safe_ele(page, f"text:{label}", timeout=0.4)
        if ele and safe_click(ele, page=page):
            logger.info("[auth_steps] 已点击切换验证方式按钮(fallback): %s", label)
            wait_page_stable(page, timeout=8)
            return True
    return False


def _select_authenticator_option_js(page) -> str:
    """用 JS 在 challenge/selection 页面优先点击 [data-challengetype="6"] 或 Google Authenticator 选项。"""
    if not hasattr(page, "run_js"):
        return ""
    labels_json = json.dumps(list(_AUTHENTICATOR_OPTION_LABELS), ensure_ascii=False)
    excl_json = json.dumps(list(_NON_AUTHENTICATOR_EXCLUSIONS), ensure_ascii=False)
    js = r"""
    return (function(labels, exclusions) {
      var norm = function(s) {
        return String(s || '').replace(/\s+/g, ' ').trim().toLowerCase();
      };
      var isVisible = function(el) {
        if (!el || el.disabled) return false;
        if (el.getAttribute && el.getAttribute('aria-disabled') === 'true') return false;
        if (el.closest && el.closest('[aria-disabled="true"]')) return false;
        if (el.closest && el.closest('[aria-hidden="true"]')) return false;
        var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0')) {
          return false;
        }
        var rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        return Boolean(rect && rect.width > 0 && rect.height > 0);
      };
      var clickNode = function(node) {
        var inner = node.querySelector && node.querySelector('[role="link"], [role="button"], button, a');
        var target = (inner && isVisible(inner)) ? inner : node;
        if (target.scrollIntoView) {
          target.scrollIntoView({ behavior: 'instant', block: 'center' });
        }
        target.click();
      };

      // 策略 1：语言无关 data-challengetype="6" (Google Authenticator TOTP)
      var type6 = Array.from(document.querySelectorAll('[data-challengetype="6"]')).filter(isVisible);
      if (type6.length > 0) {
        clickNode(type6[0]);
        return 'data-challengetype=6';
      }

      // 策略 2：按多语言文案精准匹配列表项（过滤容器节点和离线安全码/Passkey 干扰项）
      var candidates = Array.from(
        document.querySelectorAll('li, [data-challengetype], [role="link"], [role="button"], button')
      ).filter(isVisible);
      var best = null;
      var bestLen = 9999;
      for (var i = 0; i < candidates.length; i++) {
        var el = candidates[i];
        if (el.querySelectorAll && el.querySelectorAll('[data-challengetype], li').length > 1) {
          continue;
        }
        var txt = norm(el.innerText || el.textContent || (el.getAttribute && el.getAttribute('aria-label')) || '');
        if (!txt || txt.length > 180) continue;
        var matched = false;
        for (var j = 0; j < labels.length; j++) {
          if (txt.indexOf(labels[j]) !== -1) {
            matched = true;
            break;
          }
        }
        if (!matched) continue;
        var excluded = false;
        for (var k = 0; k < exclusions.length; k++) {
          if (txt.indexOf(exclusions[k]) !== -1) {
            excluded = true;
            break;
          }
        }
        if (excluded) continue;
        if (txt.length < bestLen) {
          best = { el: el, text: txt };
          bestLen = txt.length;
        }
      }
      if (best) {
        clickNode(best.el);
        return best.text;
      }
      return '';
    })(__ACC_AUTH_LABELS__, __ACC_AUTH_EXCL__);
    """.replace("__ACC_AUTH_LABELS__", labels_json).replace("__ACC_AUTH_EXCL__", excl_json)
    try:
        return str(page.run_js(js) or "").strip()
    except CancelledError:
        raise
    except Exception as exc:
        logger.debug("[auth_steps] select authenticator js error: %s", exc)
        return ""


def select_authenticator_option(page, timeout: float = 3.0) -> bool:
    """在 challenge/selection 页面选择 Google Authenticator (2FA) 选项。"""
    matched = _select_authenticator_option_js(page)
    if matched:
        logger.info("[auth_steps] 已选择 Google Authenticator 选项: %s", matched)
        wait_page_stable(page, timeout=8)
        return True

    opt = (
        safe_ele(page, 'css:[data-challengetype="6"]', timeout=timeout)
        or safe_ele(page, "text:Google Authenticator", timeout=min(timeout, 2))
        or safe_ele(page, "text:Authenticator", timeout=min(timeout, 2))
        or safe_ele(page, "text:身份验证器", timeout=1)
        or safe_ele(page, "text:验证器", timeout=1)
        or safe_ele(page, "text:驗證器", timeout=1)
    )
    if opt and safe_click(opt, page=page):
        logger.info("[auth_steps] 已选择 Google Authenticator 选项(fallback)")
        wait_page_stable(page, timeout=8)
        return True
    return False


_VISIBLE_PASSWORD_INPUT_CSS = (
    'input[name="Passwd"], '
    'input[type="password"]:not([name="hiddenPassword"]):not([aria-hidden="true"])'
)
_VISIBLE_TOTP_BASE_CSS = (
    '#totpPin, input[name="totpPin"], input[autocomplete="one-time-code"]'
)


def _focus_surface_for_input(page) -> None:
    """弹出窗口 / 后台标签页输入前先置顶，避免 Chromium 丢弃 Input.insertText。"""
    if type(page).__name__ in ("MixTab", "ChromiumTab") and hasattr(page, "run_cdp"):
        try:
            page.run_cdp("Page.bringToFront")
        except CancelledError:
            raise
        except Exception:
            pass


def _probe_visible_input_js(page, css_selector: str) -> dict | None:
    """探测页面中真正可见、可交互且在视口内的目标输入框（过滤 hiddenPassword 与滑入动画期）。

    无 ``run_js`` 或返回非 dict（测试替身）时返回 None，由调用方直接走 ``safe_ele``。
    """
    if not hasattr(page, "run_js"):
        return None
    js = r"""
    return (function(selector) {
      var ready = document.readyState === 'complete';
      var nodes = [];
      try {
        nodes = document.querySelectorAll(selector);
      } catch (_) {
        return { ready: ready, has_any: false, has_visible: false, value_len: 0 };
      }
      var vw = window.innerWidth || 0;
      var vh = window.innerHeight || 0;
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        if (!n || n.disabled) continue;
        if ((n.getAttribute && n.getAttribute('name')) === 'hiddenPassword') continue;
        if (n.getAttribute && n.getAttribute('aria-hidden') === 'true') continue;
        if (n.closest && n.closest('[aria-hidden="true"]')) continue;
        if (!n.getClientRects || !n.getClientRects().length) continue;
        var r = n.getBoundingClientRect ? n.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) continue;
        if (vw > 0 && (r.right <= 0 || r.left >= vw)) continue;
        if (vh > 0 && (r.bottom <= 0 || r.top >= vh)) continue;
        var cs = window.getComputedStyle ? getComputedStyle(n) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden' || cs.pointerEvents === 'none')) {
          continue;
        }
        if (cs && cs.opacity !== '' && parseFloat(cs.opacity) < 0.1) continue;
        return {
          ready: ready,
          has_any: nodes.length > 0,
          has_visible: true,
          value_len: String(n.value || '').length,
          value: String(n.value || '').slice(0, 32)
        };
      }
      return { ready: ready, has_any: nodes.length > 0, has_visible: false, value_len: 0 };
    })(__ACC_INPUT_SEL__);
    """.replace("__ACC_INPUT_SEL__", json.dumps(css_selector))
    try:
        res = page.run_js(js)
    except CancelledError:
        raise
    except Exception:
        return None
    return res if isinstance(res, dict) else None


def _wait_for_visible_input(page, css_selector: str, *, timeout: float) -> bool:
    """等待目标输入框真正可见且结束滑入动画，避免画面过渡过快漏抓或写进隐藏字段。"""
    deadline = time.monotonic() + max(0.0, float(timeout))
    while True:
        check_active_cancel()
        probe = _probe_visible_input_js(page, css_selector)
        if probe is None:
            return True
        if probe.get("has_visible"):
            if not probe.get("ready") and time.monotonic() < deadline:
                sleep_active_cancel(0.15)
                continue
            return True
        if time.monotonic() >= deadline:
            return False
        sleep_active_cancel(0.15)


def _set_visible_input_value_js(page, css_selector: str, value: str) -> bool:
    """兜底：当弹出窗口丢失键盘焦点导致 insertText 写入为空时，直接写入值并派发输入事件。"""
    if not hasattr(page, "run_js"):
        return False
    js = r"""
    return (function(selector, val) {
      var nodes = document.querySelectorAll(selector);
      var vw = window.innerWidth || 0;
      for (var i = 0; i < nodes.length; i++) {
        var n = nodes[i];
        if (!n || n.disabled) continue;
        if ((n.getAttribute && n.getAttribute('name')) === 'hiddenPassword') continue;
        if (n.getAttribute && n.getAttribute('aria-hidden') === 'true') continue;
        if (n.closest && n.closest('[aria-hidden="true"]')) continue;
        if (!n.getClientRects || !n.getClientRects().length) continue;
        var r = n.getBoundingClientRect ? n.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) continue;
        if (vw > 0 && (r.right <= 0 || r.left >= vw)) continue;
        var cs = window.getComputedStyle ? getComputedStyle(n) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
        if (cs && cs.opacity !== '' && parseFloat(cs.opacity) < 0.1) continue;
        n.focus && n.focus();
        var desc = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value');
        if (desc && desc.set) {
          desc.set.call(n, val);
        } else {
          n.value = val;
        }
        n.dispatchEvent(new Event('input', { bubbles: true }));
        n.dispatchEvent(new Event('change', { bubbles: true }));
        return String(n.value || '') === val;
      }
      return false;
    })(__ACC_INPUT_SEL__, __ACC_INPUT_VAL__);
    """.replace("__ACC_INPUT_SEL__", json.dumps(css_selector)).replace(
        "__ACC_INPUT_VAL__", json.dumps(value)
    )
    try:
        return page.run_js(js) is True
    except CancelledError:
        raise
    except Exception:
        return False


def _probe_value_matches(probe: dict | None, expected: str) -> bool:
    """判断输入框实际值是否等于预期值；测试替身未返回 value 时退化为非空校验。"""
    if probe is None:
        return True
    if "value" in probe:
        return str(probe.get("value") or "") == str(expected)
    return int(probe.get("value_len") or 0) > 0


def _fill_and_verify_input(page, ele, value: str, css_selector: str) -> bool:
    """输入文本并核验实际值，防止动画/失焦写空或旧内容未清空导致验证码拼接。"""
    _focus_surface_for_input(page)
    if not safe_input(ele, value, page=page, clear_first=True):
        return False
    probe = _probe_visible_input_js(page, css_selector)
    if _probe_value_matches(probe, value):
        return True
    # 首次写入可能被动画吞掉，或 Google 自定义输入框未响应 clear() 导致旧验证码残留：
    # 短等后重试，仍不匹配则用原生 setter 一次性写入完整目标值并核验。
    sleep_active_cancel(0.25)
    _focus_surface_for_input(page)
    safe_input(ele, value, page=page, clear_first=True)
    probe = _probe_visible_input_js(page, css_selector)
    if _probe_value_matches(probe, value):
        return True
    if not _set_visible_input_value_js(page, css_selector, value):
        return False
    return _probe_value_matches(_probe_visible_input_js(page, css_selector), value)


def _click_auth_next(page, next_selector: str) -> bool:
    """点击密码或验证码提交按钮，并核验点击确实执行（动画期失败时短暂等待重试一次）。"""
    for attempt in range(2):
        check_active_cancel()
        next_btn = (
            safe_ele(page, f"css:{next_selector} button", timeout=2)
            or safe_ele(page, next_selector, timeout=1)
            or safe_ele(page, "text:Next", timeout=1)
            or safe_ele(page, "text:下一步", timeout=1)
            or safe_ele(page, 'css:button[type="submit"]', timeout=1)
            or safe_ele(page, 'css:main button[jsname="LgbsSe"]', timeout=1)
            or safe_ele(page, 'css:main [role="button"][jsname="LgbsSe"]', timeout=1)
        )
        if next_btn and safe_click(next_btn, page=page):
            return True
        if attempt == 0:
            sleep_active_cancel(0.35)

    if hasattr(page, "run_js"):
        js = r"""
        return (function(nextSel) {
          var selectors = [nextSel + ' button', nextSel, 'button[type="submit"]'];
          for (var s = 0; s < selectors.length; s++) {
            var nodes = [];
            try { nodes = document.querySelectorAll(selectors[s]); } catch (_) {}
            for (var i = 0; i < nodes.length; i++) {
              var el = nodes[i];
              if (!el || el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
              if (!el.getClientRects || !el.getClientRects().length) continue;
              var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
              if (!r || r.width <= 0 || r.height <= 0) continue;
              var cs = window.getComputedStyle ? getComputedStyle(el) : null;
              if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
              el.scrollIntoView && el.scrollIntoView({ block: 'center', inline: 'nearest' });
              el.click();
              return true;
            }
          }
          return false;
        })(__ACC_NEXT_SEL__);
        """.replace("__ACC_NEXT_SEL__", json.dumps(next_selector))
        try:
            if page.run_js(js) is True:
                return True
        except CancelledError:
            raise
        except Exception:
            pass
    return False


def enter_password(page, password: str, timeout: int = 5) -> bool:
    """在页面中输入密码并点击下一步。

    Args:
        page: DrissionPage 页面对象
        password: 密码
        timeout: 等待输入框的超时秒数

    Returns:
        True 如果找到输入框并完成输入, False 如果找不到输入框
    """
    if not _wait_for_visible_input(page, _VISIBLE_PASSWORD_INPUT_CSS, timeout=timeout):
        return False

    pwd_input = (
        safe_ele(page, SEL_PASSWORD_INPUT, timeout=timeout)
        or safe_ele(
            page,
            'css:input[type="password"]:not([name="hiddenPassword"]):not([aria-hidden="true"])',
            timeout=min(timeout, 3),
        )
    )
    if not pwd_input:
        return False

    if not _fill_and_verify_input(page, pwd_input, password, _VISIBLE_PASSWORD_INPUT_CSS):
        return False
    sleep_active_cancel(0.5)
    if not _click_auth_next(page, SEL_PASSWORD_NEXT):
        return False
    wait_page_stable(page, timeout=10)
    return True


def _submit_totp_code(
    page,
    totp_secret: str,
    *,
    timeout: int = 5,
    current_url: str | None = None,
) -> bool:
    """在已到达 TOTP 输入页后填写 6 位验证码并点击下一步。

    提交的验证码必须与同一密钥上一次提交（或输入框里残留的旧验证码）不同：
    Google 对 TOTP 实施一次性校验，重复提交同一个 6 位码会直接返回
    "Wrong code. Try again."。若当前窗口的验证码已用过或即将过期，
    claim_totp_code() 会等到下一个 30 秒窗口再计算新验证码。
    """
    folded_url = (current_url if current_url is not None else _safe_url_folded(page)).casefold()
    if is_switchable_challenge_url(folded_url) or any(
        m in folded_url for m in ("challenge/pwd", "challenge/recaptcha", "challenge/captcha")
    ):
        return False

    allow_tel_fallback = "accounts.google.com" in folded_url and not any(
        blocked in folded_url
        for blocked in ("challenge/iap", "challenge/ipp", "challenge/sms", "challenge/ootp", "challenge/bc")
    )
    totp_css = _VISIBLE_TOTP_BASE_CSS
    if allow_tel_fallback:
        totp_css += ', input[type="tel"]:not(#phoneNumberId)'

    if not _wait_for_visible_input(page, totp_css, timeout=timeout):
        return False

    totp_input = (
        safe_ele(page, SEL_TOTP_INPUT, timeout=timeout)
        or safe_ele(page, 'css:input[name="totpPin"]', timeout=min(timeout, 2))
        or safe_ele(page, 'css:input[autocomplete="one-time-code"]', timeout=min(timeout, 2))
    )
    if not totp_input and allow_tel_fallback:
        totp_input = safe_ele(
            page,
            'css:input[type="tel"]:not(#phoneNumberId)',
            timeout=min(timeout, 3),
        )
    if not totp_input:
        return False

    previous_code = ""
    probe = _probe_visible_input_js(page, totp_css)
    if isinstance(probe, dict):
        digits = "".join(ch for ch in str(probe.get("value") or "") if ch.isdigit())
        if len(digits) == 6:
            previous_code = digits

    def _find_totp_input():
        ele = (
            safe_ele(page, SEL_TOTP_INPUT, timeout=min(timeout, 2))
            or safe_ele(page, 'css:input[name="totpPin"]', timeout=min(timeout, 2))
            or safe_ele(page, 'css:input[autocomplete="one-time-code"]', timeout=min(timeout, 2))
        )
        if not ele and allow_tel_fallback:
            ele = safe_ele(
                page,
                'css:input[type="tel"]:not(#phoneNumberId)',
                timeout=min(timeout, 3),
            )
        return ele

    code = claim_totp_code(
        totp_secret,
        avoid_codes={previous_code} if previous_code else (),
    )
    # 等待新 TOTP 周期期间页面可能已刷新，重新定位输入框再填写
    refreshed_input = _find_totp_input()
    if refreshed_input:
        totp_input = refreshed_input
    if not _fill_and_verify_input(page, totp_input, code, totp_css):
        release_totp_code(totp_secret, code)
        return False
    sleep_active_cancel(0.5)
    if not _click_auth_next(page, SEL_TOTP_NEXT):
        release_totp_code(totp_secret, code)
        return False
    wait_page_stable(page, timeout=10)
    return True


def enter_totp(page, totp_secret: str, timeout: int = 5) -> bool:
    """在页面中输入 TOTP 验证码并点击下一步。

    支持完整二验切换链路：
      1. 非 TOTP 二验页 (如 challenge/dp 手机推送、Passkey、短信等) → 点击 Try another way
      2. challenge/selection 页面 → 选择 Google Authenticator (2FA)
      3. challenge/totp 页面 → 输入 6 位 TOTP 验证码并提交

    Args:
        page: DrissionPage 页面对象
        totp_secret: TOTP 密钥
        timeout: 等待输入框的超时秒数

    Returns:
        True 如果成功输入验证码, False 如果找不到输入框或缺少密钥
    """
    if not totp_secret:
        return False

    current_url = _safe_url_folded(page)
    if any(m in current_url for m in ("challenge/pwd", "challenge/recaptcha", "challenge/captcha")):
        return False

    # 1. 若当前停在非 TOTP 二验页（如手机推送 challenge/dp），先点 Try another way
    if is_switchable_challenge_url(current_url):
        if click_try_another_way(page):
            current_url = _safe_url_folded(page)
        else:
            return False

    # 2. 若在 challenge/selection 页面, 先选择 Google Authenticator；未直接露出时尝试再点一次 Try another way
    for attempt in range(2):
        if not is_selection_challenge_url(current_url):
            break
        if select_authenticator_option(page, timeout=min(timeout, 3)):
            current_url = _safe_url_folded(page)
            break
        if attempt == 0 and click_try_another_way(page):
            current_url = _safe_url_folded(page)
            continue
        return False

    return _submit_totp_code(page, totp_secret, timeout=timeout, current_url=current_url)


def switch_challenge_to_totp(
    page,
    totp_secret: str,
    *,
    allow_selection_try_another: bool = True,
) -> str:
    """推进一步非 TOTP 二验切换或 2FA 验证码提交。

    Returns:
        "totp_submitted"          已输入并提交 6 位 2FA 验证码
        "selected_authenticator"  已在选择页选中 Google Authenticator，等待跳到输入页
        "clicked_try_another_way" 已点击 Try another way 切换验证方式
        ""                        无可用切换动作
    """
    if not totp_secret:
        return ""

    current_url = _safe_url_folded(page)
    if "accounts.google." not in current_url or "challenge" not in current_url:
        return ""
    if any(m in current_url for m in ("challenge/recaptcha", "challenge/captcha", "challenge/pwd")):
        return ""

    if is_selection_challenge_url(current_url):
        if select_authenticator_option(page, timeout=2.0):
            after_url = _safe_url_folded(page)
            if (
                not is_switchable_challenge_url(after_url)
                and (not is_selection_challenge_url(after_url) or bool(safe_ele(page, SEL_TOTP_INPUT, timeout=0.3)))
            ):
                if _submit_totp_code(page, totp_secret, timeout=3, current_url=after_url):
                    return "totp_submitted"
            return "selected_authenticator"
        if allow_selection_try_another and click_try_another_way(page):
            return "clicked_try_another_way"
        return ""

    if is_totp_input_page(page, current_url):
        return "totp_submitted" if _submit_totp_code(page, totp_secret, timeout=3, current_url=current_url) else ""

    if is_switchable_challenge_url(current_url):
        return "clicked_try_another_way" if click_try_another_way(page) else ""

    return ""
