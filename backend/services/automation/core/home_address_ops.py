"""Google 账号 Home address 前置门禁。

所有自动化操作在真正开始前，都必须确认当前登录会话的
``myaccount.google.com/personal-info`` 中 Home address 为 ``Not set``。
如果存在地址，则进入详情页移除，并重新加载个人信息页复核；只有明确看到
``Not set`` 后才允许原操作继续。

该确认状态只绑定到当前页面对象、目标账号和当前 Google 登录 cookie 指纹。
浏览器重启、切换账号或登录会话变化后都会重新检查。
"""
from __future__ import annotations

import hashlib
import json
import logging
import threading
import time
import weakref
from urllib.parse import parse_qs, urlsplit

from core.parsing import normalize_email, with_google_hl
from services.auth_steps import selection_without_authenticator
from services.automation.types import (
    AutomationResult,
    CancelledError,
    ErrorCode,
    StepTracker,
    check_active_cancel,
    sleep_active_cancel,
)
from services.browser import (
    _email_identity_candidates,
    _is_accounts_google_url,
    _is_myaccount_authenticated_url,
    _page_text_snapshot,
    _sanitize_url_for_display,
    _selection_no_totp_outcome,
    _url_host_path,
    diagnose_google_login_state,
    login_with_detail,
)
from services.page_wait import safe_click, safe_ele, safe_navigate, wait_page_stable
from services.recaptcha_solver import solve_recaptcha_if_enabled

logger = logging.getLogger(__name__)

GOOGLE_PERSONAL_INFO_URL = "https://myaccount.google.com/personal-info"

# 使用 hl=en 时页面通常是英文；这里仍保留 Google 常见语言的精确文案，
# 防止账号语言设置覆盖 hl 参数或页面局部沿用账号语言时漏识别。
HOME_ADDRESS_LABELS = (
    "home address",
    "家庭住址",
    "家庭地址",
    "住家地址",
    "自宅の住所",
    "집 주소",
    "dirección de casa",
    "dirección particular",
    "adresse personnelle",
    "adresse du domicile",
    "wohnadresse",
    "privatadresse",
    "endereço residencial",
    "endereço de casa",
    "indirizzo di casa",
    "indirizzo residenziale",
    "домашний адрес",
    "عنوان المنزل",
    "घर का पता",
    "ev adresi",
    "địa chỉ nhà",
    "ที่อยู่บ้าน",
    "alamat rumah",
    "huisadres",
    "adres domowy",
    "домашня адреса",
    "hemadress",
    "domácí adresa",
    "διεύθυνση κατοικίας",
    "כתובת הבית",
)

NOT_SET_LABELS = (
    "not set",
    "not specified",
    "未设置",
    "未設定",
    "尚未設定",
    "設定されていません",
    "설정 안 됨",
    "no establecido",
    "no configurado",
    "sin configurar",
    "non défini",
    "non renseignée",
    "nicht festgelegt",
    "nicht eingetragen",
    "não definido",
    "não configurado",
    "non impostato",
    "non definito",
    "не указан",
    "не задан",
    "غير محدد",
    "सेट नहीं है",
    "ayarlanmadı",
    "belirtilmemiş",
    "chưa đặt",
    "belum diatur",
    "niet ingesteld",
    "nie ustawiono",
    "не вказано",
    "ej inställd",
    "nenastaveno",
    "δεν έχει οριστεί",
    "לא הוגדר",
    "belum ditetapkan",
    "hindi pa nakatakda",
)

REMOVE_LABELS = (
    "remove",
    "remove address",
    "remove home address",
    "delete",
    "删除",
    "移除",
    "刪除",
    "移除",
    "削除",
    "삭제",
    "제거",
    "quitar",
    "eliminar",
    "supprimer",
    "entfernen",
    "remover",
    "rimuovi",
    "удалить",
    "إزالة",
    "हटाएं",
    "kaldır",
    "xóa",
    "ลบ",
    "hapus",
    "verwijderen",
    "usuń",
    "видалити",
    "ta bort",
    "odstranit",
    "κατάργηση",
    "הסר",
    "tanggalin",
)

CONFIRM_LABELS = (
    "remove",
    "remove address",
    "remove home address",
    "delete",
    "confirm",
    "yes",
    "ok",
    "删除",
    "移除",
    "確認",
    "确认",
    "确定",
    "确定",
    "删掉",
    "刪除",
    "削除",
    "確認",
    "삭제",
    "확인",
    "eliminar",
    "confirmar",
    "sí",
    "supprimer",
    "confirmer",
    "oui",
    "entfernen",
    "bestätigen",
    "ja",
    "remover",
    "confirmar",
    "sim",
    "rimuovi",
    "conferma",
    "sì",
    "удалить",
    "подтвердить",
    "да",
    "إزالة",
    "تأكيد",
    "हटाएं",
    "पुष्टि करें",
)

_SESSION_COOKIE_NAMES = frozenset(
    {
        "SID",
        "HSID",
        "SSID",
        "APISID",
        "SAPISID",
        "LSID",
        "__Secure-1PSID",
        "__Secure-3PSID",
        "__Host-1PLSID",
        "__Host-3PLSID",
    }
)

_LOGIN_ERROR_CODE_MAP = {
    "captcha_required": ErrorCode.CAPTCHA_REQUIRED,
    "manual_verification_required": ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    "invalid_credentials": ErrorCode.INVALID_CREDENTIALS,
    "login_rejected": ErrorCode.LOGIN_REJECTED,
    "account_abandoned": ErrorCode.ACCOUNT_ABANDONED,
}

_ROW_WAIT_SECONDS = 20.0
_REMOVE_CONFIRM_WAIT_SECONDS = 4.0
_SESSION_CACHE_TTL_SECONDS = 12 * 60 * 60

# page 对象必须弱引用，避免浏览器关闭后缓存阻止 GC；真正是否可复用还会结合
# 账号 + 当前登录 cookie 指纹校验。
_verified_sessions = weakref.WeakKeyDictionary()
_verified_sessions_lock = threading.Lock()


def _unindexed_step_callback(on_step):
    """门禁与业务函数各有自己的 StepTracker，去掉数字序号避免前端按序号互相覆盖。"""
    if on_step is None:
        return None

    def _emit(payload):
        if isinstance(payload, dict):
            payload = dict(payload)
            payload.pop("step", None)
        on_step(payload)

    return _emit


_SCAN_HOME_ADDRESS_ROW_JS = r"""
const labels = JSON.parse(arguments[0]).map(v => v.toLowerCase());
const notSetLabels = JSON.parse(arguments[1]).map(v => v.toLowerCase());
const marker = arguments[2];
const norm = value => String(value || '')
  .replace(/\u00a0/g, ' ')
  .replace(/\s+/g, ' ')
  .trim()
  .toLowerCase();
const visible = el => {
  if (!el || !el.getClientRects) return false;
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
};
const textOf = el => norm(el.innerText || el.textContent || '');
const labelSet = new Set(labels);
const notSetSet = new Set(notSetLabels);
const nodes = Array.from(document.querySelectorAll('h1,h2,h3,h4,span,div,p'));
const candidates = [];

for (const el of nodes) {
  if (!visible(el)) continue;
  const title = textOf(el);
  if (!labelSet.has(title)) continue;
  let hasSameTextChild = false;
  for (const child of Array.from(el.children || [])) {
    if (visible(child) && textOf(child) === title) {
      hasSameTextChild = true;
      break;
    }
  }
  if (hasSameTextChild) continue;

  let row = el;
  let rowText = title;
  let clickTarget = null;
  for (let depth = 0; depth < 8; depth++) {
    const parent = row.parentElement;
    if (!parent) break;
    const parentText = textOf(parent);
    if (parentText.length > 260) break;
    row = parent;
    rowText = parentText;
    if (!clickTarget && row.matches && row.matches('a,button,[role="button"],[tabindex]')) {
      clickTarget = row;
    }
    if (rowText.length > title.length) break;
  }

  const remainder = norm(rowText.replace(title, '')).replace(/[.,。.!！]+$/g, '');
  let state = 'pending';
  if (remainder) {
    const isNotSet = Array.from(notSetSet).some(label => remainder === label || remainder.startsWith(label + ' '));
    state = isNotSet ? 'not_set' : 'set';
  }

  if (!clickTarget) {
    let cursor = row;
    for (let depth = 0; depth < 5 && cursor; depth++) {
      if (cursor.matches && cursor.matches('a,button,[role="button"],[jsaction],[tabindex]')) {
        clickTarget = cursor;
        break;
      }
      cursor = cursor.parentElement;
    }
  }
  if (!clickTarget) clickTarget = row;
  candidates.push({state, title, rowText, row, clickTarget});
}

if (!candidates.length) {
  return JSON.stringify({state: 'missing', marker: ''});
}

// 优先读取已经渲染出状态的项；同一页面有响应式重复 DOM 时取文本最短的完整行。
candidates.sort((a, b) => {
  const stateRank = item => item.state === 'not_set' ? 0 : item.state === 'set' ? 1 : 2;
  const rank = stateRank(a) - stateRank(b);
  return rank || a.rowText.length - b.rowText.length;
});
const best = candidates[0];
if (best.state !== 'pending') {
  best.clickTarget.setAttribute('data-accops-home-address', marker);
}
return JSON.stringify({
  state: best.state,
  marker: best.state === 'pending' ? '' : marker,
  title: best.title,
  rowText: best.rowText,
});
"""


_SCAN_REMOVE_BUTTON_JS = r"""
const labels = JSON.parse(arguments[0]).map(v => v.toLowerCase());
const marker = arguments[1];
const norm = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
const visible = el => {
  if (!el || !el.getClientRects) return false;
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
};
const labelSet = new Set(labels);
const nodes = Array.from(document.querySelectorAll('button,[role="button"],a,div,span'));
for (const el of nodes) {
  if (!visible(el) || !labelSet.has(norm(el.innerText || el.textContent))) continue;
  let descendantSame = false;
  for (const child of Array.from(el.children || [])) {
    if (visible(child) && labelSet.has(norm(child.innerText || child.textContent))) {
      descendantSame = true;
      break;
    }
  }
  if (descendantSame) continue;
  let target = el;
  let cursor = el;
  for (let depth = 0; depth < 4 && cursor; depth++) {
    if (cursor.matches && cursor.matches('button,[role="button"],a,[jsaction]')) {
      target = cursor;
      break;
    }
    cursor = cursor.parentElement;
  }
  target.setAttribute('data-accops-home-remove', marker);
  return JSON.stringify({found: true, marker});
}
return JSON.stringify({found: false, marker: ''});
"""


_SCAN_REMOVE_CONFIRM_JS = r"""
const labels = JSON.parse(arguments[0]).map(v => v.toLowerCase());
const marker = arguments[1];
const norm = value => String(value || '').replace(/\s+/g, ' ').trim().toLowerCase();
const visible = el => {
  if (!el || !el.getClientRects) return false;
  const style = window.getComputedStyle(el);
  if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
  const rect = el.getBoundingClientRect();
  return rect.width > 0 && rect.height > 0;
};
const dialogs = Array.from(document.querySelectorAll('[role="dialog"],[role="alertdialog"],[aria-modal="true"]'))
  .filter(visible);
if (!dialogs.length) return JSON.stringify({found: false, marker: ''});
const labelSet = new Set(labels);
for (const dialog of dialogs) {
  const nodes = Array.from(dialog.querySelectorAll('button,[role="button"],a,div,span'));
  for (const el of nodes) {
    if (!visible(el) || !labelSet.has(norm(el.innerText || el.textContent))) continue;
    let descendantSame = false;
    for (const child of Array.from(el.children || [])) {
      if (visible(child) && labelSet.has(norm(child.innerText || child.textContent))) {
        descendantSame = true;
        break;
      }
    }
    if (descendantSame) continue;
    let target = el;
    let cursor = el;
    for (let depth = 0; depth < 4 && cursor && dialog.contains(cursor); depth++) {
      if (cursor.matches && cursor.matches('button,[role="button"],a,[jsaction]')) {
        target = cursor;
        break;
      }
      cursor = cursor.parentElement;
    }
    target.setAttribute('data-accops-home-confirm', marker);
    return JSON.stringify({found: true, marker});
  }
}
return JSON.stringify({found: false, marker: ''});
"""


def clear_home_address_session_cache() -> None:
    """清空进程内 Home address 会话确认缓存（测试用）。"""
    with _verified_sessions_lock:
        _verified_sessions.clear()


def _session_fingerprint(page) -> str:
    """用当前 Google 登录 cookie 生成只在本进程比较的会话指纹。"""
    raw = None
    try:
        raw = page.cookies(all_domains=True)
    except TypeError:
        try:
            raw = page.cookies()
        except Exception:
            return ""
    except Exception:
        return ""
    if not isinstance(raw, (list, tuple)):
        return ""

    parts = []
    for cookie in raw:
        if not isinstance(cookie, dict):
            continue
        name = str(cookie.get("name") or "")
        if name not in _SESSION_COOKIE_NAMES:
            continue
        domain = str(cookie.get("domain") or "").lower()
        if "google.com" not in domain:
            continue
        parts.append(f"{domain}|{name}|{cookie.get('value') or ''}")
    if not parts:
        return ""
    parts.sort()
    return hashlib.sha256("\n".join(parts).encode("utf-8")).hexdigest()


def _session_can_reuse(page, email: str) -> bool:
    fingerprint = _session_fingerprint(page)
    if not fingerprint:
        return False
    try:
        with _verified_sessions_lock:
            record = _verified_sessions.get(page)
    except TypeError:
        return False
    if not record:
        return False
    record_email, record_fp, verified_at = record
    if time.monotonic() - verified_at > _SESSION_CACHE_TTL_SECONDS:
        with _verified_sessions_lock:
            _verified_sessions.pop(page, None)
        return False
    same_email = record_email == normalize_email(email)
    same_session = record_fp == fingerprint
    if not (same_email and same_session):
        with _verified_sessions_lock:
            _verified_sessions.pop(page, None)
        return False
    return True


def _remember_verified_session(page, email: str) -> None:
    fingerprint = _session_fingerprint(page)
    if not fingerprint:
        return
    try:
        with _verified_sessions_lock:
            _verified_sessions[page] = (
                normalize_email(email),
                fingerprint,
                time.monotonic(),
            )
    except TypeError:
        # 极少数替代 page 实现不支持弱引用；宁可每次检查，也不能错误复用。
        logger.debug("page 不支持弱引用，跳过 Home address 会话缓存")


def _coerce_login_error_code(raw) -> ErrorCode:
    if isinstance(raw, ErrorCode):
        return raw
    value = str(raw or "").strip()
    if value in _LOGIN_ERROR_CODE_MAP:
        return _LOGIN_ERROR_CODE_MAP[value]
    try:
        return ErrorCode(value)
    except ValueError:
        return ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED


def _login_outcome_failure(outcome, tracker: StepTracker) -> AutomationResult:
    error_code = _coerce_login_error_code(getattr(outcome, "error_code", ""))
    reason = str(getattr(outcome, "reason", "") or "登录未完成")
    message = f"Home address 前置检查未通过：{reason}"
    tracker.step("检查 Home address", "fail", message)
    return tracker.result(
        False,
        message,
        step="home_address_preflight_login",
        extra={
            "needs_manual": bool(
                getattr(outcome, "needs_manual", False)
                or error_code
                in {
                    ErrorCode.CAPTCHA_REQUIRED,
                    ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                }
            ),
            "current_url": getattr(outcome, "url", "") or "",
        },
        error_code=error_code,
    )


def _failure(
    tracker: StepTracker,
    message: str,
    *,
    step: str,
    error_code: ErrorCode = ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED,
    current_url: str = "",
) -> AutomationResult:
    tracker.step("检查 Home address", "fail", message)
    safe_url = _sanitize_url_for_display(current_url) if current_url else ""
    return tracker.result(
        False,
        message,
        step=step,
        extra={
            "needs_manual": True,
            **({"current_url": safe_url} if safe_url else {}),
        },
        error_code=error_code,
    )


def _resolve_profile_credentials(profile_id: int | None) -> tuple[str, str, str, str]:
    """从 profile 关联账号补全门禁所需登录材料，绝不写入日志。"""
    if profile_id is None:
        return "", "", "", ""
    try:
        from models.database import get_db_session
        from models.orm import BrowserProfile
        from services.automation.persistence import decrypt_field

        with get_db_session() as db:
            profile = db.query(BrowserProfile).filter(BrowserProfile.id == profile_id).first()
            account = profile.account if profile else None
            if account is None:
                return "", "", "", ""
            return (
                str(account.email or ""),
                str(decrypt_field(account.password) or ""),
                str(decrypt_field(account.totp_secret) or ""),
                str(decrypt_field(account.recovery_email) or ""),
            )
    except Exception as exc:
        logger.debug("profile #%s 账号材料读取失败: %s", profile_id, exc)
        return "", "", "", ""


def _ensure_authenticated(
    page,
    *,
    email: str,
    password: str,
    totp_secret: str,
    recovery_email: str,
    tracker: StepTracker,
    cancel_token=None,
) -> AutomationResult | None:
    check_active_cancel(cancel_token)
    try:
        outcome = login_with_detail(
            page,
            email,
            password,
            totp_secret,
            recovery_email,
            on_step=tracker.step,
            cancel_token=cancel_token,
        )
    except CancelledError:
        raise
    except Exception as exc:
        logger.exception("Home address 前置登录异常")
        return _failure(
            tracker,
            f"Home address 前置检查未通过：登录会话确认异常（{type(exc).__name__}）",
            step="home_address_preflight_login",
        )
    if getattr(outcome, "success", False):
        return None
    return _login_outcome_failure(outcome, tracker)


def _is_auth_page(url: str) -> bool:
    lower = (url or "").lower()
    host, _ = _url_host_path(lower)
    return (
        _is_accounts_google_url(lower)
        or host == "accounts.google.com"
        or "/challenge/recaptcha" in lower
        or "/challenge/captcha" in lower
    )


def _blocked_page_result(
    page,
    url: str,
    html: str,
    text: str,
    *,
    has_totp: bool,
    tracker: StepTracker,
    cancel_token=None,
    captcha_attempted: bool,
) -> tuple[AutomationResult | None, bool]:
    """识别登录/人机验证阻断。返回 (失败结果, 是否刚刚解过打码)。"""
    if not _is_auth_page(url):
        return None, False

    if selection_without_authenticator(page, url, text):
        return (
            _login_outcome_failure(
                _selection_no_totp_outcome(url, phase="home_address"),
                tracker,
            ),
            False,
        )

    early_diagnosed = diagnose_google_login_state(
        url,
        html,
        text,
        has_totp=has_totp,
        phase="home_address",
    )
    if early_diagnosed is not None and early_diagnosed.error_code == "account_abandoned":
        return _login_outcome_failure(early_diagnosed, tracker), False

    if not captcha_attempted and (
        "/challenge/recaptcha" in url.lower()
        or "/challenge/captcha" in url.lower()
        or "recaptcha" in html.lower()
    ):
        solved = solve_recaptcha_if_enabled(
            page,
            task_label="Home address 检查",
            on_step=tracker.step,
            cancel_token=cancel_token,
        )
        if solved:
            wait_page_stable(page, timeout=5)
            sleep_active_cancel(0.4, cancel_token)
        # 打码成功后页面可能进入下一步，也可能被 Google 导向废弃页；打码失败
        # 同样需要刷新，避免用过期的 reCAPTCHA 快照覆盖新出现的废弃号判定。
        url, html, text = _page_text_snapshot(page)
        abandoned = diagnose_google_login_state(
            url,
            html,
            text,
            has_totp=has_totp,
            phase="home_address",
        )
        if abandoned is not None and abandoned.error_code == "account_abandoned":
            return _login_outcome_failure(abandoned, tracker), False
        if solved:
            return None, True

    diagnosed = diagnose_google_login_state(
        url,
        html,
        text,
        has_totp=has_totp,
        phase="home_address",
    )
    if diagnosed is not None:
        return _login_outcome_failure(diagnosed, tracker), False

    return (
        _failure(
            tracker,
            "Home address 前置检查被 Google 登录或验证页面阻断，原操作未执行",
            step="home_address_preflight_blocked",
            current_url=url,
        ),
        False,
    )


def _scan_home_address_row(page) -> dict:
    marker = f"accops-home-address-{time.monotonic_ns()}"
    raw = page.run_js(
        _SCAN_HOME_ADDRESS_ROW_JS,
        json.dumps(HOME_ADDRESS_LABELS, ensure_ascii=False),
        json.dumps(NOT_SET_LABELS, ensure_ascii=False),
        marker,
    )
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        return {"state": "missing", "marker": ""}
    if not isinstance(data, dict):
        return {"state": "missing", "marker": ""}
    state = str(data.get("state") or "missing")
    if state not in {"not_set", "set", "pending", "missing"}:
        state = "missing"
    return {
        "state": state,
        "marker": str(data.get("marker") or ""),
        "title": str(data.get("title") or ""),
        "rowText": str(data.get("rowText") or ""),
    }


def _current_authuser(page) -> str:
    """沿用当前已登录账号的 authuser 索引，避免多账号会话误打开默认账号。"""
    try:
        url = _page_text_snapshot(page)[0]
        parsed = urlsplit(url or "")
        values = parse_qs(parsed.query).get("authuser", [])
        if values and values[0].isdigit():
            return values[0]
        parts = [part for part in parsed.path.split("/") if part]
        if len(parts) >= 2 and parts[0] == "u" and parts[1].isdigit():
            return parts[1]
    except Exception:
        pass
    return "0"


def _open_personal_info(
    page,
    *,
    authuser: str = "0",
    cancel_token=None,
) -> None:
    base = GOOGLE_PERSONAL_INFO_URL
    target = with_google_hl(f"{base}?authuser={authuser}")
    safe_navigate(page, target, min_wait=2.0)
    check_active_cancel(cancel_token)


def _wait_home_address_row(
    page,
    *,
    email: str,
    has_totp: bool,
    tracker: StepTracker,
    cancel_token=None,
    timeout: float | None = None,
) -> tuple[dict, AutomationResult | None]:
    """等待个人信息页渲染并读取 Home address；身份不明时绝不读取/点击。"""
    identity_candidates = _email_identity_candidates(email)
    deadline = time.monotonic() + (_ROW_WAIT_SECONDS if timeout is None else max(0.0, timeout))
    captcha_attempted = False
    saw_authenticated_page = False
    last_state = "missing"
    last_url = ""

    while True:
        check_active_cancel(cancel_token)
        url, html, text = _page_text_snapshot(page)
        last_url = url
        blocked, just_solved = _blocked_page_result(
            page,
            url,
            html,
            text,
            has_totp=has_totp,
            tracker=tracker,
            cancel_token=cancel_token,
            captcha_attempted=captcha_attempted,
        )
        if just_solved:
            captcha_attempted = True
            continue
        if blocked is not None:
            return {"state": "blocked", "marker": ""}, blocked

        if _is_myaccount_authenticated_url(url):
            saw_authenticated_page = True
            haystack = f"{html}\n{text}".casefold()
            identity_confirmed = any(candidate in haystack for candidate in identity_candidates)
            if identity_confirmed:
                try:
                    scan = _scan_home_address_row(page)
                except CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("读取 Home address 行失败: %s", exc)
                    scan = {"state": "missing", "marker": ""}
                last_state = scan.get("state", "missing")
                if last_state in {"not_set", "set"}:
                    return scan, None

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_active_cancel(min(0.45, remaining), cancel_token)

    if saw_authenticated_page:
        # myaccount URL 已加载但邮箱身份一直不匹配：可能是切错账号，也可能页面渲染异常。
        # 两种情况下都不能操作，避免移除了别家账号的地址。
        return (
            {"state": "identity_mismatch", "marker": ""},
            _failure(
                tracker,
                "Home address 前置检查未通过：无法确认当前页面属于目标账号，原操作未执行",
                step="home_address_identity_not_confirmed",
                current_url=last_url,
            ),
        )
    return (
        {"state": last_state, "marker": ""},
        _failure(
            tracker,
            "Home address 前置检查未通过：个人信息页未加载或页面结构异常，原操作未执行",
            step="home_address_row_not_found",
            current_url=last_url,
        ),
    )


def _click_marked(page, attribute: str, marker: str) -> bool:
    selector = f'css:[{attribute}="{marker}"]'
    element = safe_ele(page, selector, timeout=4, retries=2)
    if element and safe_click(element, page=page, retries=2):
        return True
    try:
        return bool(
            page.run_js(
                "const el = document.querySelector(arguments[0]);"
                "if (!el) return false; el.click(); return true;",
                f'[{attribute}="{marker}"]',
            )
        )
    except CancelledError:
        raise
    except Exception:
        return False


def _wait_for_remove_button(
    page,
    *,
    email: str,
    has_totp: bool,
    tracker: StepTracker,
    cancel_token=None,
    timeout: float = 15.0,
) -> tuple[dict, AutomationResult | None]:
    marker = f"accops-home-remove-{time.monotonic_ns()}"
    deadline = time.monotonic() + timeout
    captcha_attempted = False
    last_url = ""
    while True:
        check_active_cancel(cancel_token)
        url, html, text = _page_text_snapshot(page)
        last_url = url
        blocked, just_solved = _blocked_page_result(
            page,
            url,
            html,
            text,
            has_totp=has_totp,
            tracker=tracker,
            cancel_token=cancel_token,
            captcha_attempted=captcha_attempted,
        )
        if just_solved:
            captcha_attempted = True
            continue
        if blocked is not None:
            return {"found": False, "marker": ""}, blocked
        try:
            raw = page.run_js(
                _SCAN_REMOVE_BUTTON_JS,
                json.dumps(REMOVE_LABELS, ensure_ascii=False),
                marker,
            )
            data = json.loads(raw) if isinstance(raw, str) else raw
        except CancelledError:
            raise
        except Exception:
            data = None
        if isinstance(data, dict) and data.get("found"):
            return {"found": True, "marker": marker}, None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_active_cancel(min(0.4, remaining), cancel_token)
    return (
        {"found": False, "marker": ""},
        _failure(
            tracker,
            "Home address 已设置，但详情页未找到可用的 Remove 按钮，原操作未执行",
            step="home_address_remove_button_not_found",
            current_url=last_url,
        ),
    )


def _click_remove_confirmation_if_present(page, *, cancel_token=None) -> bool:
    marker = f"accops-home-confirm-{time.monotonic_ns()}"
    try:
        raw = page.run_js(
            _SCAN_REMOVE_CONFIRM_JS,
            json.dumps(CONFIRM_LABELS, ensure_ascii=False),
            marker,
        )
        data = json.loads(raw) if isinstance(raw, str) else raw
    except CancelledError:
        raise
    except Exception:
        return False
    if not isinstance(data, dict) or not data.get("found"):
        return False
    clicked = _click_marked(page, "data-accops-home-confirm", marker)
    if clicked:
        wait_page_stable(page, timeout=8)
        sleep_active_cancel(0.7, cancel_token)
    return clicked


def _remove_home_address_once(
    page,
    scan: dict,
    *,
    email: str,
    has_totp: bool,
    tracker: StepTracker,
    cancel_token=None,
) -> AutomationResult | None:
    marker = str(scan.get("marker") or "")
    if not marker or not _click_marked(page, "data-accops-home-address", marker):
        return _failure(
            tracker,
            "Home address 已设置，但点击住址行失败，原操作未执行",
            step="home_address_row_click_failed",
            current_url=_page_text_snapshot(page)[0],
        )
    wait_page_stable(page, timeout=10)
    sleep_active_cancel(0.5, cancel_token)

    remove_scan, blocker = _wait_for_remove_button(
        page,
        email=email,
        has_totp=has_totp,
        tracker=tracker,
        cancel_token=cancel_token,
    )
    if blocker is not None:
        return blocker
    if not _click_marked(page, "data-accops-home-remove", remove_scan["marker"]):
        return _failure(
            tracker,
            "Home address 详情页的 Remove 按钮点击失败，原操作未执行",
            step="home_address_remove_click_failed",
            current_url=_page_text_snapshot(page)[0],
        )

    # 有的地区/版本会弹二次确认，有的点击后直接清空。最多等待数秒观察弹窗；
    # 没弹窗时不会重复点击原 Remove 按钮。
    deadline = time.monotonic() + _REMOVE_CONFIRM_WAIT_SECONDS
    while time.monotonic() < deadline:
        check_active_cancel(cancel_token)
        if _click_remove_confirmation_if_present(page, cancel_token=cancel_token):
            break
        sleep_active_cancel(0.35, cancel_token)
    else:
        wait_page_stable(page, timeout=5)
    return None


def ensure_home_address_removed_sync(
    page,
    *,
    profile_id: int | None = None,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult | None:
    """确保当前会话 Home address 为 Not set；失败返回结果并阻止原操作。

    返回值 ``None`` 才代表放行。成功移除并复核后会按页面会话缓存确认状态，
    同一登录会话内的后续操作直接复用，不会重复导航或移除。
    """
    check_active_cancel(cancel_token)
    tracker = StepTracker(
        "home_address_preflight",
        _unindexed_step_callback(on_step),
    )

    if profile_id is not None and (not email or not password or not totp_secret):
        resolved_email, resolved_password, resolved_totp, resolved_recovery = (
            _resolve_profile_credentials(profile_id)
        )
        email = email or resolved_email
        password = password or resolved_password
        totp_secret = totp_secret or resolved_totp
        recovery_email = recovery_email or resolved_recovery
    email = str(email or "").strip()
    if not email:
        return _failure(
            tracker,
            "Home address 前置检查未通过：无法确定当前浏览器对应的账号，原操作未执行",
            step="home_address_account_unknown",
        )

    if _session_can_reuse(page, email):
        return None

    tracker.step("检查 Home address", "info", "确认当前会话已完成住址清理")
    blocker = _ensure_authenticated(
        page,
        email=email,
        password=password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        tracker=tracker,
        cancel_token=cancel_token,
    )
    if blocker is not None:
        return blocker

    has_totp = bool(totp_secret)
    authuser = _current_authuser(page)
    last_url = ""

    # 正常一次移除后再做一次复核。若移除后服务端同步延迟、首轮复核仍是旧地址，
    # 再允许一次有上限的重试；两次移除后仍必须重新打开页面复核，失败即阻断。
    for check_number in range(3):
        _open_personal_info(page, authuser=authuser, cancel_token=cancel_token)
        scan, blocker = _wait_home_address_row(
            page,
            email=email,
            has_totp=has_totp,
            tracker=tracker,
            cancel_token=cancel_token,
        )
        if blocker is not None:
            return blocker
        last_url = _page_text_snapshot(page)[0]
        if scan.get("state") == "not_set":
            _remember_verified_session(page, email)
            if check_number == 0:
                tracker.step("检查 Home address", "ok", "Home address 未设置")
            else:
                tracker.step("检查 Home address", "ok", "Home address 已移除并复核为 Not set")
            return None
        if scan.get("state") != "set":
            return _failure(
                tracker,
                "Home address 前置检查未通过：未能明确确认住址状态，原操作未执行",
                step="home_address_state_unknown",
                current_url=last_url,
            )

        if check_number >= 2:
            break
        tracker.step(
            "移除 Home address",
            "info",
            f"检测到已设置住址，开始移除（{check_number + 1}/2）",
        )
        blocker = _remove_home_address_once(
            page,
            scan,
            email=email,
            has_totp=has_totp,
            tracker=tracker,
            cancel_token=cancel_token,
        )
        if blocker is not None:
            return blocker
        tracker.step("移除 Home address", "ok", "已点击移除，正在返回个人信息页复核")
        # 下一轮会重新打开个人信息页，确保验证的是 Google 服务端状态而不是当前表单残留。

    last_snapshot_url = _page_text_snapshot(page)[0]
    return _failure(
        tracker,
        "Home address 已执行移除，但重新加载后仍不是 Not set；已阻止原操作继续",
        step="home_address_remove_not_verified",
        current_url=last_snapshot_url or last_url,
    )
