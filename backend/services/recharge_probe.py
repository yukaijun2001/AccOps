"""账号充值支持检测。

判定标准严格对应 Google AI Ultra 20x limits：
- 打开 Google One Plans 页面；
- 选中 ``20x limits``；
- 点击 Ultra 卡片里的 ``Get started``；
- 能够打开 ``tokenized.play.google.com/eacquire/multiline`` 并出现
  “Start by adding a payment method” 及至少一种添加支付方式入口，才判定支持充值。

采购页面的 URL 由 Google One 前端动态生成，offer token/签名无法稳定地用纯 HTTP
复刻，因此这里复用账号已登录的浏览器会话，只监听真实页面产生的 eacquire 响应。
整个过程只读：不会提交支付方式，也不会点击任何真实付款按钮。
"""

from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlsplit

from core.parsing import with_google_hl
from models.database import get_db_session
from models.orm import Account
from services.payments_api import GOOGLE_DOMAIN_COOKIES

logger = logging.getLogger(__name__)

RECHARGE_STATUS_UNKNOWN = ""
RECHARGE_STATUS_SUPPORTED = "supported"
RECHARGE_STATUS_UNSUPPORTED = "unsupported"
RECHARGE_STATUS_ERROR = "error"

RECHARGE_PLAN_URL = with_google_hl("https://one.google.com/plans?g1_last_touchpoint=37&g1_landing_page=1")
EAQUIRE_PATH = "/eacquire/multiline"

PLAN_WAIT_SECONDS = 16.0
PAYMENT_WAIT_SECONDS = 15.0
PLAN_POLL_INTERVAL = 0.45
RECHARGE_PROBE_MAX_CONCURRENCY = 0

_POPUP_HEADING = "start by adding a payment method"
_PAYMENT_METHOD_MARKERS = (
    "add card",
    "add paypal",
    "add venmo",
    "add cash app pay",
    "pay on your phone",
)

_ACTIVE_PROBE_ACCOUNTS: set[int] = set()
_ACTIVE_PROBE_LOCK = threading.Lock()


@dataclass(frozen=True)
class RechargeProbeOutcome:
    """浏览器实测结果（status 可为 supported/unsupported/auth_expired/error）。"""

    status: str
    message: str


def _normalize_html_text(raw: str | None) -> str:
    text = html.unescape(raw or "")
    # Google 内嵌数据常用 JSON/JS 转义；展开后文本匹配才不会漏掉跨标签文案。
    text = (
        text.replace("\\u003c", "<")
        .replace("\\u003e", ">")
        .replace("\\u0026", "&")
        .replace('\\"', '"')
        .replace("\\n", " ")
    )
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).casefold()


def parse_recharge_popup_html(raw: str | None) -> bool:
    """从 eacquire/结算 iframe HTML 判断是否出现添加支付方式入口。"""
    text = _normalize_html_text(raw)
    if not text or _POPUP_HEADING not in text:
        return False
    return any(marker in text for marker in _PAYMENT_METHOD_MARKERS)


def _parse_cookies_json(raw: str | None) -> dict[str, str]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if k and v is not None}


def _host_path(url: str) -> tuple[str, str]:
    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return "", ""
    return (parts.hostname or "").casefold(), (parts.path or "").casefold()


def _is_login_url(url: str) -> bool:
    host, path = _host_path(url)
    if host.startswith("accounts.google."):
        return True
    return host.endswith(".google.com") and ("/servicelogin" in path or "/signin" in path)


def _is_one_google_url(url: str) -> bool:
    host, _ = _host_path(url)
    return host == "one.google.com" or host.endswith(".one.google.com")


def _page_url(page) -> str:
    try:
        return str(getattr(page, "url", "") or "")
    except Exception:
        return ""


def _run_js_dict(page, script: str) -> dict[str, Any]:
    try:
        raw = page.run_js(script)
    except Exception:
        return {}
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


_PLAN_STATE_JS = r"""
return (function() {
  function norm(el) {
    return String((el && (el.innerText || el.textContent)) || '')
      .replace(/\s+/g, ' ').trim().toLowerCase();
  }
  function visible(el) {
    if (!el || !el.getClientRects || !el.getClientRects().length) return false;
    var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
    if (style && (
      style.display === 'none' ||
      style.visibility === 'hidden' ||
      style.pointerEvents === 'none'
    )) return false;
    var rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  }
  function clearMarker(name) {
    var old = document.querySelectorAll('[' + name + ']');
    for (var i = 0; i < old.length; i++) old[i].removeAttribute(name);
  }

  clearMarker('data-acc-ultra20x');
  clearMarker('data-acc-ultra-start');

  var radios = Array.prototype.slice.call(
    document.querySelectorAll('button[role="radio"], [role="radio"]')
  );
  var radio = null;
  for (var i = 0; i < radios.length; i++) {
    var rb = radios[i];
    if (!visible(rb)) continue;
    var rt = norm(rb);
    if (rt === '20x limits' ||
        (rt.indexOf('20x') !== -1 && /limit|限制/.test(rt)) ||
        (rt.indexOf('20×') !== -1 && /limit|限制/.test(rt))) {
      radio = rb;
      break;
    }
  }
  if (!radio) {
    return JSON.stringify({
      found: false, checked: false, start_found: false, url: location.href
    });
  }

  var card = radio;
  var startButton = null;
  for (var depth = 0; card && depth < 12; depth++, card = card.parentElement) {
    var cardText = norm(card);
    if (cardText.indexOf('google ai ultra') === -1) continue;
    var buttons = Array.prototype.slice.call(
      card.querySelectorAll('button, [role="button"]')
    );
    for (var j = 0; j < buttons.length; j++) {
      var btn = buttons[j];
      if (!visible(btn)) continue;
      var bt = norm(btn);
      if (bt === 'get started' || bt === 'start now') {
        startButton = btn;
        break;
      }
    }
    if (startButton) break;
  }

  radio.setAttribute('data-acc-ultra20x', '1');
  if (startButton) startButton.setAttribute('data-acc-ultra-start', '1');
  return JSON.stringify({
    found: true,
    checked: String(radio.getAttribute('aria-checked') || '').toLowerCase() === 'true',
    start_found: Boolean(startButton),
    url: location.href
  });
})();
"""


def _inspect_plan_page(tab) -> dict[str, Any]:
    return _run_js_dict(tab, _PLAN_STATE_JS)


def _click_marked(tab, attribute: str) -> bool:
    selector = f'css:[{attribute}="1"]'
    try:
        ele = tab.ele(selector, timeout=2)
    except Exception:
        return False
    if not ele:
        return False
    try:
        from services.page_wait import safe_click

        return bool(safe_click(ele, retries=2, page=tab))
    except Exception as exc:
        logger.debug("[recharge] 点击标记元素失败 (%s): %s", attribute, exc)
        return False


def _inject_saved_google_cookies(tab, cookies: Mapping[str, str]) -> None:
    """登录态丢失时，优先把数据库中已保存的 Google 顶域 Cookie 注入临时标签页。"""
    if not cookies:
        return
    for name in sorted(GOOGLE_DOMAIN_COOKIES):
        value = cookies.get(name)
        if not value:
            continue
        cookie = {
            "name": name,
            "value": str(value),
            "domain": ".google.com",
            "path": "/",
            "secure": True,
        }
        try:
            tab.set.cookies(cookie)
        except Exception as exc:
            logger.debug("[recharge] 注入 Cookie %s 失败: %s", name, exc)


def _page_body_text(tab) -> str:
    try:
        raw = tab.run_js("return (document.body && document.body.innerText) ? document.body.innerText : ''")
    except Exception:
        return ""
    return re.sub(r"\s+", " ", str(raw or "")).strip().casefold()


def _collect_frame_htmls(tab) -> list[tuple[str, str]]:
    snapshots: list[tuple[str, str]] = []
    try:
        main_html = tab.run_js("return document.documentElement ? document.documentElement.outerHTML : ''")
    except Exception:
        main_html = ""
    if main_html:
        snapshots.append((_page_url(tab), str(main_html)))

    frames = []
    try:
        frames = tab.get_frames() or []
    except Exception:
        frames = []
    for frame in frames:
        try:
            frame_html = frame.run_js("return document.documentElement ? document.documentElement.outerHTML : ''")
        except Exception:
            continue
        if not frame_html:
            continue
        try:
            frame_url = str(getattr(frame, "url", "") or "")
        except Exception:
            frame_url = ""
        snapshots.append((frame_url, str(frame_html)))
    return snapshots


def _packet_body_text(packet) -> tuple[str, int, str]:
    try:
        response = packet.response
        raw_body = response.body
        status = int(response.status or 0)
        headers = getattr(response, "headers", {}) or {}
        location = ""
        try:
            location = str(headers.get("location") or headers.get("Location") or "")
        except Exception:
            location = ""
    except Exception:
        return "", 0, ""

    if isinstance(raw_body, bytes):
        body = raw_body.decode("utf-8", errors="replace")
    elif isinstance(raw_body, str):
        body = raw_body
    elif raw_body is None:
        body = ""
    else:
        try:
            body = json.dumps(raw_body, ensure_ascii=False)
        except Exception:
            body = str(raw_body)
    return body, status, location


def _wait_for_plan(tab) -> dict[str, Any]:
    deadline = time.monotonic() + PLAN_WAIT_SECONDS
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        if _is_login_url(_page_url(tab)):
            return {"login_required": True}
        state = _inspect_plan_page(tab)
        if state.get("found"):
            return state
        time.sleep(PLAN_POLL_INTERVAL)
    state["login_required"] = _is_login_url(_page_url(tab))
    return state


def _wait_for_radio_checked(tab, timeout: float = 4.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        state = _inspect_plan_page(tab)
        if state.get("found") and state.get("checked"):
            return state
        time.sleep(0.35)
    return _inspect_plan_page(tab)


def _run_home_address_preflight(
    tab,
    *,
    profile_id: int,
    email: str,
) -> RechargeProbeOutcome | None:
    """执行所有账号操作共享的 Home address 前置门禁。"""
    from services.account_abandoned import mark_account_abandoned_by_profile
    from services.automation.core.home_address_ops import ensure_home_address_removed_sync
    from services.automation.types import ErrorCode

    try:
        gate = ensure_home_address_removed_sync(
            tab,
            profile_id=profile_id,
            email=email,
        )
    except Exception as exc:
        logger.exception(
            "[recharge] 账号 #profile=%s 的 Home address 前置检查异常",
            profile_id,
        )
        return RechargeProbeOutcome(
            "error",
            f"Home address 前置检查异常: {type(exc).__name__}",
        )

    if gate is None:
        return None

    error_code = getattr(gate, "error_code", None)
    if error_code == ErrorCode.ACCOUNT_ABANDONED:
        mark_account_abandoned_by_profile(profile_id)
    probe_status = "auth_expired" if error_code == ErrorCode.COOKIES_EXPIRED else "error"
    message = str(getattr(gate, "message", "") or "Home address 前置检查未通过").strip()
    return RechargeProbeOutcome(probe_status, message[:255])


def _probe_recharge_in_tab(
    tab,
    saved_cookies: Mapping[str, str],
) -> RechargeProbeOutcome:
    """在单个临时标签页中完成一次真实 UI + eacquire 响应检测。"""
    from services.page_wait import safe_navigate

    try:
        safe_navigate(tab, RECHARGE_PLAN_URL, timeout=30.0, min_wait=2.0)
    except Exception as exc:
        return RechargeProbeOutcome("error", f"打开 Google One 套餐页失败: {exc}")

    if _is_login_url(_page_url(tab)):
        _inject_saved_google_cookies(tab, saved_cookies)
        try:
            safe_navigate(tab, RECHARGE_PLAN_URL, timeout=30.0, min_wait=2.0)
        except Exception as exc:
            return RechargeProbeOutcome("error", f"注入登录态后打开套餐页失败: {exc}")

    if _is_login_url(_page_url(tab)):
        return RechargeProbeOutcome(
            "auth_expired",
            "账号登录态已失效，无法打开 Google One 套餐页",
        )

    if not _is_one_google_url(_page_url(tab)):
        return RechargeProbeOutcome(
            "error",
            f"未进入 Google One 套餐页（当前: {_page_url(tab)[:120] or '未知'}）",
        )

    state = _wait_for_plan(tab)
    if state.get("login_required"):
        return RechargeProbeOutcome(
            "auth_expired",
            "Google 登录态已失效，无法检测 Ultra 20x 充值入口",
        )
    if not state.get("found"):
        body = _page_body_text(tab)
        if body and any(marker in body for marker in ("google one", "choose the plan", "google ai ultra", "upgrade")):
            return RechargeProbeOutcome(
                "unsupported",
                "套餐页未提供 Google AI Ultra 20x limits 升级入口",
            )
        return RechargeProbeOutcome("error", "Google One 套餐页未加载出 Ultra 20x 入口")

    selected = bool(state.get("checked"))
    wrong_selection_attempts = 0
    while not selected and wrong_selection_attempts < 2:
        wrong_selection_attempts += 1
        state = _inspect_plan_page(tab)
        if not state.get("found"):
            break
        if not _click_marked(tab, "data-acc-ultra20x"):
            time.sleep(0.7)
            continue
        state = _wait_for_radio_checked(tab)
        selected = bool(state.get("found") and state.get("checked"))

    if not selected:
        return RechargeProbeOutcome("error", "未能选中 Google AI Ultra 20x limits")

    state = _inspect_plan_page(tab)
    if not state.get("found"):
        return RechargeProbeOutcome("error", "选中 20x 后套餐卡片消失")
    if not state.get("start_found"):
        return RechargeProbeOutcome(
            "unsupported",
            "Google AI Ultra 20x limits 未提供可点击的充值入口",
        )

    listener = None
    packet = None
    try:
        listener = tab.listen
        listener.start(targets=[EAQUIRE_PATH], method="GET")
        if not _click_marked(tab, "data-acc-ultra-start"):
            return RechargeProbeOutcome("error", "点击 Ultra 20x Get started 失败")
        packet = listener.wait(
            count=1,
            timeout=PAYMENT_WAIT_SECONDS,
            fit_count=False,
        )
    except Exception as exc:
        logger.warning("[recharge] 监听 eacquire 请求失败: %s", exc)
    finally:
        if listener is not None:
            try:
                listener.stop()
            except Exception:
                pass

    if packet:
        body, status_code, location = _packet_body_text(packet)
        if status_code in (401, 403) or "accounts.google." in location:
            return RechargeProbeOutcome(
                "auth_expired",
                "Google 登录态已失效，无法打开 Ultra 20x 结算页",
            )
        if body and parse_recharge_popup_html(body):
            return RechargeProbeOutcome(
                "supported",
                "Ultra 20x limits 支持充值：已出现添加支付方式入口",
            )
        if body:
            return RechargeProbeOutcome(
                "unsupported",
                "已打开 Ultra 20x 结算页，但未出现添加支付方式入口",
            )

    # 极少数情况下 DrissionPage 监听会错过 iframe，但页面 DOM 已渲染出结果；
    # 再扫描一次当前标签页及子 frame，避免把真实可充值误判为不支持。
    snapshots = _collect_frame_htmls(tab)
    for _, frame_html in snapshots:
        if parse_recharge_popup_html(frame_html):
            return RechargeProbeOutcome(
                "supported",
                "Ultra 20x limits 支持充值：已出现添加支付方式入口",
            )

    return RechargeProbeOutcome(
        "unsupported",
        "已点击 Ultra 20x Get started，但未弹出添加支付方式页面",
    )


def _persist_result(
    account_id: int,
    *,
    status: str,
    message: str,
    checked_at: datetime | None = None,
) -> tuple[str, str]:
    now = checked_at or datetime.now(UTC)
    persisted_status = (
        status if status in (RECHARGE_STATUS_SUPPORTED, RECHARGE_STATUS_UNSUPPORTED) else RECHARGE_STATUS_ERROR
    )
    compact_message = (message or "").strip()[:255]
    with get_db_session() as db:
        account = db.get(Account, account_id)
        if account is not None:
            account.recharge_status = persisted_status
            account.recharge_message = compact_message
            account.recharge_checked_at = now
            account.updated_at = now
    return persisted_status, now.isoformat()


def _result_payload(
    account_id: int,
    email: str,
    status: str,
    message: str,
    *,
    recharge_status: str = "",
    checked_at: str | None = None,
) -> dict[str, Any]:
    return {
        "account_id": account_id,
        "email": email,
        "status": status,
        "recharge_status": recharge_status,
        "message": message,
        "checked_at": checked_at,
    }


def _try_acquire_probe_guard(account_id: int) -> bool:
    with _ACTIVE_PROBE_LOCK:
        if account_id in _ACTIVE_PROBE_ACCOUNTS:
            return False
        _ACTIVE_PROBE_ACCOUNTS.add(account_id)
        return True


def _release_probe_guard(account_id: int) -> None:
    with _ACTIVE_PROBE_LOCK:
        _ACTIVE_PROBE_ACCOUNTS.discard(account_id)


async def probe_account_recharge(account_id: int) -> dict[str, Any]:
    """检测单个账号的 Ultra 20x 充值支持，并把结果落库。"""
    if not _try_acquire_probe_guard(account_id):
        return _result_payload(
            account_id,
            "",
            "busy",
            "该账号正在检测充值支持，请稍候",
        )

    profile_id: int | None = None
    started_browser = False
    acquired_activity = False
    temporary_tab = None
    email = ""
    try:
        with get_db_session() as db:
            account = db.get(Account, account_id)
            if account is None:
                return _result_payload(account_id, "", "not_found", "账号不存在")
            email = account.email or ""
            cookies = _parse_cookies_json(account.cookies_json)
            account_status = (account.status or "").strip()

        if account_status in ("abandoned", "unusable"):
            message = "账号已标记为废弃号/无法使用，已停止充值检测"
            persisted, checked_at = _persist_result(
                account_id,
                status=RECHARGE_STATUS_ERROR,
                message=message,
            )
            return _result_payload(
                account_id,
                email,
                "error",
                message,
                recharge_status=persisted,
                checked_at=checked_at,
            )

        from services.automation.browser_profiles import ensure_account_browser_profile
        from services.browser import browser_manager

        profile, was_running = ensure_account_browser_profile(account_id)
        profile_id = int(profile.id)

        if not was_running:
            if not cookies:
                message = "账号未保存登录 Cookies，请先登录后再检测充值"
                persisted, checked_at = _persist_result(
                    account_id,
                    status=RECHARGE_STATUS_ERROR,
                    message=message,
                )
                return _result_payload(
                    account_id,
                    email,
                    "no_login",
                    message,
                    recharge_status=persisted,
                    checked_at=checked_at,
                )
            try:
                await browser_manager.launch(profile, wait_timeout=30)
                started_browser = True
            except Exception as exc:
                if not browser_manager.is_running(profile_id):
                    message = f"启动账号浏览器失败: {exc}"
                    persisted, checked_at = _persist_result(
                        account_id,
                        status=RECHARGE_STATUS_ERROR,
                        message=message,
                    )
                    return _result_payload(
                        account_id,
                        email,
                        "error",
                        message,
                        recharge_status=persisted,
                        checked_at=checked_at,
                    )
                # 其它请求刚好已经启动了同一个 profile；后续使用临时标签页，
                # 不抢占当前活动页。
                was_running = True

        browser_manager.acquire_activity(profile_id, action="recharge-probe")
        acquired_activity = True
        page = browser_manager.get_page(profile_id)
        if page is None:
            message = "账号浏览器未启动，无法检测充值"
            persisted, checked_at = _persist_result(
                account_id,
                status=RECHARGE_STATUS_ERROR,
                message=message,
            )
            return _result_payload(
                account_id,
                email,
                "error",
                message,
                recharge_status=persisted,
                checked_at=checked_at,
            )

        if was_running:
            temporary_tab = await asyncio.to_thread(
                page.new_tab,
                "about:blank",
                False,
                True,
            )
            tab = temporary_tab
        else:
            tab = await asyncio.to_thread(lambda: page.latest_tab)

        preflight_blocked = await asyncio.to_thread(
            _run_home_address_preflight,
            tab,
            profile_id=profile_id,
            email=email,
        )
        if preflight_blocked is not None:
            persisted, checked_at = _persist_result(
                account_id,
                status=preflight_blocked.status,
                message=preflight_blocked.message,
            )
            return _result_payload(
                account_id,
                email,
                preflight_blocked.status,
                preflight_blocked.message,
                recharge_status=persisted,
                checked_at=checked_at,
            )

        outcome = await asyncio.to_thread(
            _probe_recharge_in_tab,
            tab,
            cookies,
        )

        persisted, checked_at = _persist_result(
            account_id,
            status=outcome.status,
            message=outcome.message,
        )
        return _result_payload(
            account_id,
            email,
            outcome.status,
            outcome.message,
            recharge_status=persisted,
            checked_at=checked_at,
        )
    except Exception as exc:
        logger.exception("[recharge] 检测账号 #%s 充值支持异常", account_id)
        message = f"检测充值支持异常: {exc}"
        try:
            persisted, checked_at = _persist_result(
                account_id,
                status=RECHARGE_STATUS_ERROR,
                message=message,
            )
        except Exception:
            persisted, checked_at = RECHARGE_STATUS_ERROR, None
        return _result_payload(
            account_id,
            email,
            "error",
            message,
            recharge_status=persisted,
            checked_at=checked_at,
        )
    finally:
        if temporary_tab is not None:
            try:
                await asyncio.to_thread(temporary_tab.close)
            except Exception:
                pass
        if acquired_activity and profile_id is not None:
            try:
                from services.browser import browser_manager

                browser_manager.release_activity(profile_id)
            except Exception:
                pass
        if started_browser and profile_id is not None:
            try:
                from services.browser import browser_manager

                if browser_manager.is_running(profile_id):
                    await browser_manager.stop(
                        profile_id,
                        save_cookies=True,
                        clear_account_job=False,
                    )
            except Exception as exc:
                logger.warning(
                    "[recharge] 检测完成后关闭临时浏览器失败 (profile_id=%s): %s",
                    profile_id,
                    exc,
                )
        _release_probe_guard(account_id)


async def batch_probe_recharges(
    account_ids: list[int] | None = None,
    *,
    only_unknown: bool = False,
    max_concurrency: int = RECHARGE_PROBE_MAX_CONCURRENCY,
) -> dict[str, Any]:
    """并发检测多个账号的充值支持；0 表示不额外限制，遵循系统浏览器并发配置。"""
    targets: list[tuple[int, str]] = []
    with get_db_session() as db:
        if account_ids:
            unique_ids = list(dict.fromkeys(account_ids))
            found = {account.id: account for account in db.query(Account).filter(Account.id.in_(unique_ids)).all()}
            ordered = [found[aid] for aid in unique_ids if aid in found]
        else:
            query = db.query(Account).filter(
                (Account.status.is_(None)) | (Account.status == ""),
                Account.cookies_json.isnot(None),
                Account.cookies_json != "",
            )
            if only_unknown:
                query = query.filter((Account.recharge_status.is_(None)) | (Account.recharge_status == ""))
            ordered = query.order_by(Account.id.asc()).all()
        targets = [(account.id, account.email or "") for account in ordered]

    if not targets:
        return {
            "total": 0,
            "supported_count": 0,
            "unsupported_count": 0,
            "error_count": 0,
            "no_login_count": 0,
            "message": "没有需要检测充值支持的账号（请确认账号已登录并保存 Cookies）",
            "results": [],
        }

    semaphore = asyncio.Semaphore(max(1, min(max_concurrency, len(targets)))) if max_concurrency > 0 else None

    async def _probe_one(account_id: int, email: str) -> dict[str, Any]:
        async def _run() -> dict[str, Any]:
            try:
                result = await probe_account_recharge(account_id)
            except Exception as exc:
                logger.warning(
                    "[recharge] 批量检测账号 #%s 异常: %s",
                    account_id,
                    exc,
                )
                result = _result_payload(
                    account_id,
                    email,
                    "error",
                    f"检测异常: {exc}",
                )
            if not result.get("email"):
                result["email"] = email
            return result

        if semaphore is None:
            return await _run()
        async with semaphore:
            return await _run()

    results = await asyncio.gather(*(_probe_one(account_id, email) for account_id, email in targets))
    order_map = {account_id: idx for idx, (account_id, _) in enumerate(targets)}
    results.sort(key=lambda item: order_map.get(int(item["account_id"]), 0))

    supported_count = sum(1 for r in results if r.get("status") == "supported")
    unsupported_count = sum(1 for r in results if r.get("status") == "unsupported")
    no_login_count = sum(1 for r in results if r.get("status") in ("no_login", "auth_expired"))
    error_count = sum(
        1 for r in results if r.get("status") not in ("supported", "unsupported", "no_login", "auth_expired")
    )

    parts: list[str] = []
    if supported_count:
        parts.append(f"支持充值 {supported_count}")
    if unsupported_count:
        parts.append(f"不支持 {unsupported_count}")
    if no_login_count:
        parts.append(f"登录失效 {no_login_count}")
    if error_count:
        parts.append(f"失败 {error_count}")
    summary = "、".join(parts) if parts else "无变化"

    return {
        "total": len(results),
        "supported_count": supported_count,
        "unsupported_count": unsupported_count,
        "error_count": error_count,
        "no_login_count": no_login_count,
        "message": f"充值检测完成（共 {len(results)} 个）：{summary}",
        "results": results,
    }


__all__ = [
    "RECHARGE_STATUS_ERROR",
    "RECHARGE_STATUS_SUPPORTED",
    "RECHARGE_STATUS_UNKNOWN",
    "RECHARGE_STATUS_UNSUPPORTED",
    "batch_probe_recharges",
    "parse_recharge_popup_html",
    "probe_account_recharge",
]
