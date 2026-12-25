"""Google 账号“登出除本机之外的所有设备”自动化。

流程：
1. 进入 myaccount.google.com/device-activity；
2. 读取当前会话，以及同一电脑分组内的全部子会话（含 Inactive 历史会话）；
3. 逐个打开详情页，避开 ``Your current session``，点击 Sign out 并确认；
4. 返回设备列表复核，直到只剩当前会话。

安全约束：
- 详情页再次校验当前会话标记，绝不对当前会话点击 Sign out；
- 遇到 Google 登录/重验证/人机验证时返回可人工续跑的结果；
- 同一设备连续登出后仍在活跃列表时立即失败，不循环空点；
- 每一步有总时限与设备数上限，失败时不虚报成功。
"""

from __future__ import annotations

import json
import logging
import re
import time
from urllib.parse import urlsplit, urlunsplit

from core.parsing import with_google_hl
from services.automation.core.totp_rebind_ops import (
    _JS_HELPERS,
    _click_button,
    _ensure_ready_for_rebind,
    _read_screen,
    _sleep_cancellable,
)
from services.automation.types import (
    AutomationResult,
    CancelledError,
    ErrorCode,
    StepTracker,
    check_active_cancel,
)
from services.page_wait import (
    safe_click,
    safe_ele,
    safe_navigate,
    wait_page_stable,
)

logger = logging.getLogger(__name__)

GOOGLE_DEVICE_ACTIVITY_URL = "https://myaccount.google.com/device-activity"
SIGNOUT_OTHER_DEVICES_ACTION = "signout-others"
SIGNOUT_TASK_LABEL = "登出其他设备"

# 可被单测覆盖的时序参数
LIST_READY_TIMEOUT = 18.0
DETAIL_READY_TIMEOUT = 12.0
SIGN_OUT_SETTLE_TIMEOUT = 12.0
POLL_SECONDS = 0.5
MAX_TOTAL_SECONDS = 300.0
MAX_SIGN_OUT_DEVICES = 50
MAX_REAUTH_ATTEMPTS = 3
MAX_NO_PROGRESS = 2
# 详情页连续加载失败（400 Bad Request / 超时）时，单台设备在一轮里最多重试次数
MAX_DETAIL_FAILURES = 3
# 一轮里所有设备都处理完后，对仍加载失败的设备最多再重试几轮
MAX_DETAIL_RETRY_PASSES = 2
# 主循环最大迭代次数（含重试），避免异常页面导致死循环
MAX_LOOP_ITERATIONS = 200
# 设备详情页点击后，连续确认仍在设备列表才判定没有发生跳转，
# 避免 Google 单页应用尚未完成路由时过早回到列表重复点击。
LIST_CONFIRM_POLLS = 4
# 详情页 URL 已切换后，多确认一次 DOM 状态，避免把尚未替换掉的旧列表内容
# 误判成当前会话或已登出。
DETAIL_CONFIRM_POLLS = 2
# Google 的 continue 参数被反复嵌套时 URL 会急剧膨胀（线上已出现 14KB+），
# 正常详情链接远小于该阈值。
URL_CLEANUP_LENGTH_THRESHOLD = 1024

# Google 的 400 Bad Request 错误页（详情 URL 被判定为 malformed）。
# 这是网络/链接层面的临时失败，不是人机验证，必须回到设备列表重新定位后重试。
_BAD_REQUEST_MARKERS = (
    "400. that's an error",
    "400. that’s an error",
    "error 400 (bad request)",
    "the server cannot process the request because it is malformed",
    "400. 这是一个错误",
    "400. 這是一個錯誤",
    "400. エラーが発生しました",
    "400. 오류입니다",
    "400. une erreur s'est produite",
    "400. une erreur s’est produite",
    "400. se ha producido un error",
    "400. es ist ein fehler aufgetreten",
    "400. ocorreu um erro",
    "400. произошла ошибка",
    "400. bir hata oluştu",
    "400. đã xảy ra lỗi",
    "400. เกิดข้อผิดพลาด",
    "400. si è verificato un errore",
    "400. er is een fout opgetreden",
    "400. wystąpił błąd",
    "400. حدث خطأ",
    "400. यह एक त्रुटि है",
    "服务器无法处理该请求",
    "伺服器無法處理該請求",
    "リクエストの形式が正しくない",
    "요청 형식이 잘못되어",
)

_BAD_REQUEST_TITLE_MARKERS = (
    "error 400 (bad request)",
    "400 (bad request)",
    "400（错误请求）",
    "400 (错误请求)",
    "400（錯誤要求）",
    "400 (錯誤要求)",
    "400 (不正なリクエスト)",
    "400（不正なリクエスト）",
    "400 (잘못된 요청)",
    "400（잘못된 요청）",
    "400 (requête incorrecte)",
    "400 (ungültige anfrage)",
    "400 (solicitud incorrecta)",
    "400 (solicitação inválida)",
    "400 (неверный запрос)",
    "400 (yêu cầu không hợp lệ)",
    "400 (permintaan tidak valid)",
    "400 (คำขอไม่ถูกต้อง)",
)

_BAD_REQUEST_ERROR_WORDS = (
    "error",
    "错误",
    "錯誤",
    "エラー",
    "오류",
    "erreur",
    "fehler",
    "erro",
    "ошибка",
    "lỗi",
    "kesalahan",
    "ข้อผิดพลาด",
    "errore",
    "fout",
    "błąd",
    "hata",
    "خطأ",
    "त्रुटि",
)

_BAD_REQUEST_LINE_RE = re.compile(r"(?m)^\s*400\s*[.。]")

_CURRENT_MARKERS = (
    "your current session",
    "current session",
    "this device",
    "this is your current session",
    "当前会话",
    "當前工作階段",
    "当前设备",
    "目前的工作階段",
    "本设备",
    "このデバイス",
    "現在のセッション",
    "현재 세션",
    "이 기기",
)

_SIGNED_OUT_MARKERS = (
    "signed out",
    "logged out",
    "已退出",
    "已登出",
    "已注销",
    "登出成功",
    "ログアウトしました",
    "로그아웃됨",
    "로그아웃되었습니다",
)

_SIGN_OUT_LABELS = (
    "sign out",
    "log out",
    "退出",
    "退出登录",
    "登出",
    "注销",
    "登出账号",
    "ログアウト",
    "로그아웃",
)

_SIGN_OUT_EXCLUDES = (
    "sign out all",
    "sign out of all",
    "sign out everywhere",
    "sign out all devices",
    "log out all",
    "退出所有",
    "退出全部",
    "登出所有",
    "登出全部",
    "所有设备",
)

_MANAGE_DEVICE_LABELS = (
    "manage all devices",
    "manage devices",
    "管理所有设备",
    "管理所有裝置",
    "管理所有裝置",
    "すべてのデバイスを管理",
    "모든 기기 관리",
)

_DEVICE_LIST_READY_MARKERS = (
    "your devices",
    "devices you",
    "where you're signed in",
    "where you’re signed in",
    "您的设备",
    "您的裝置",
    "您的设备",
    "デバイス",
    "기기",
)

_NO_OTHER_DEVICES_MARKERS = (
    "no other devices",
    "no devices",
    "only this device",
    "没有其他设备",
    "沒有其他裝置",
    "没有设备",
    "他のデバイスはありません",
    "다른 기기 없음",
)


def _norm(value: str) -> str:
    return " ".join(str(value or "").replace("’", "'").replace("‘", "'").split()).casefold()


def _contains_any(text: str, markers: tuple[str, ...]) -> bool:
    lowered = _norm(text)
    return any(_norm(marker) in lowered for marker in markers)


def _is_bad_request_text(text: str) -> bool:
    """判断文本是否为 Google 的 400 Bad Request 错误页。"""
    lowered = (text or "").casefold()
    if not lowered:
        return False
    if any(marker in lowered for marker in _BAD_REQUEST_MARKERS):
        return True
    # 本地化兜底：Google 错误页正文以 "400." 开头，并带对应语言的“错误”字样。
    return bool(_BAD_REQUEST_LINE_RE.search(lowered)) and any(
        word in lowered for word in _BAD_REQUEST_ERROR_WORDS
    )


def _is_bad_request_page(screen: dict) -> bool:
    """识别 Google 的 400 Bad Request 错误页（详情 URL 被判定为 malformed）。"""
    if _is_bad_request_text(screen.get("combined_l") or ""):
        return True
    html = (screen.get("html") or "").casefold()
    title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.S)
    if not title_match:
        return False
    return any(marker in title_match.group(1) for marker in _BAD_REQUEST_TITLE_MARKERS)


def _is_device_detail_path(path: str) -> bool:
    """判断当前路径是否为设备详情页（/device-activity/id/<id>），而非设备列表页。"""
    cleaned = (path or "").rstrip("/")
    return cleaned.startswith("/device-activity/") and cleaned != "/device-activity"


def _clean_detail_url(href: str) -> str:
    """从设备详情链接提取不带嵌套 continue 参数的干净详情 URL。"""
    raw = (href or "").strip()
    if not raw:
        return ""
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return ""
    host = (parsed.hostname or "").casefold()
    if host and host != "myaccount.google.com":
        return ""
    path = parsed.path or ""
    if "/device-activity/" not in path:
        return ""
    return with_google_hl(urlunsplit(("https", "myaccount.google.com", path, "", "")))


def _needs_url_cleanup(url: str) -> bool:
    """判断 Google 链接是否带有嵌套 continue 或异常长度，需先清理再访问。"""
    raw = (url or "").strip()
    if not raw:
        return False
    folded = raw.casefold()
    return len(raw) >= URL_CLEANUP_LENGTH_THRESHOLD or folded.count("continue") > 1


_JS_DETAIL_STATUS_TEXT = r"""
return (() => {
  const parts = [];
  const push = (value) => {
    if (value) parts.push(String(value));
  };
  if (document.body) push(document.body.innerText || '');
  if (document.title) push(document.title);
  const nodes = document.querySelectorAll('[aria-label], [title], [role="status"], [role="alert"]');
  for (const el of nodes) {
    push(el.getAttribute('aria-label'));
    push(el.getAttribute('title'));
  }
  const walkShadow = (root, depth) => {
    if (!root || depth > 4 || !root.querySelectorAll) return;
    for (const el of root.querySelectorAll('*')) {
      if (el.shadowRoot) {
        push(el.shadowRoot.textContent || '');
        walkShadow(el.shadowRoot, depth + 1);
      }
    }
  };
  walkShadow(document, 0);
  return parts.join('\n').slice(0, 20000);
})()
"""


def _read_detail_status_text(page) -> str:
    """补充读取 aria-label / title / shadow DOM 文本，避免 innerText 漏掉状态。"""
    if not hasattr(page, "run_js"):
        return ""
    try:
        return str(page.run_js(_JS_DETAIL_STATUS_TEXT) or "")
    except CancelledError:
        raise
    except Exception:
        check_active_cancel()
        return ""


def _js_norm_helper() -> str:
    return (
        _JS_HELPERS
        + r"""
  const hasAny = (text, values) => {
    const t = norm(text);
    return values.some((v) => t.includes(norm(v)));
  };
"""
    )


_JS_DEVICE_ROWS_HELPER = (
    _js_norm_helper()
    + r"""
  // Google 会把同一台电脑下的多条会话放在同一个分组卡片中；每条会话右侧
  // 通常各有指向 device-activity/<id> 的链接，其中也包含 "Inactive for N days"
  // 的历史会话。先收集详情链接，再补上仅通过 data-device-id 暴露的会话卡片，
  // 并剔除包含其他候选节点的父级容器，避免分组标题覆盖内部会话。
  const detailHrefFor = (el) => {
    if (!el || !el.getAttribute) return '';
    const anchor = el.tagName === 'A' ? el : (el.closest ? el.closest('a[href]') : null);
    if (!anchor) return '';
    let url;
    try {
      url = new URL(anchor.getAttribute('href') || '', window.location.href);
    } catch (_) {
      return '';
    }
    if (url.hostname !== window.location.hostname) return '';
    const path = (url.pathname || '').replace(/\/+$/, '');
    if (!path.includes('/device-activity/') || path === '/device-activity') return '';
    return url.href;
  };

  const rawDeviceRows = Array.from(
    document.querySelectorAll('[data-device-id], a[href*="device-activity/"]')
  ).filter(isVisible).filter((el) => {
    const isDetailLink = el.matches && el.matches('a[href*="device-activity/"]');
    return !isDetailLink || Boolean(detailHrefFor(el));
  });
  const source = rawDeviceRows.filter((el) => {
    return !rawDeviceRows.some((other) => other !== el && el.contains && el.contains(other));
  });

  const deviceIdFor = (el) => {
    const own = el.getAttribute ? el.getAttribute('data-device-id') : '';
    if (own) return String(own);
    const wrapper = el.closest ? el.closest('[data-device-id]') : null;
    return wrapper ? String(wrapper.getAttribute('data-device-id') || '') : '';
  };

  const rowText = (el) => {
    let node = el;
    for (let depth = 0; depth < 5; depth += 1) {
      const parent = node.parentElement;
      if (!parent) break;
      if (source.some((other) => other !== node && parent.contains(other))) break;
      node = parent;
    }
    const visibleText = node.innerText || node.textContent || '';
    const aria = node.getAttribute ? (node.getAttribute('aria-label') || '') : '';
    return (visibleText + ' ' + aria).trim();
  };
"""
)


_JS_LIST_DEVICES = (
    "/* accops-signout-list */ return (() => {\n"
    + _JS_DEVICE_ROWS_HELPER
    + r"""
  const currentMarkers = __CURRENT__;
  const signedOutMarkers = __SIGNED_OUT__;
  const readyMarkers = __READY__;
  const emptyMarkers = __EMPTY__;

  const rows = source.map((el, index) => {
    const text = rowText(el);
    return {
      id: deviceIdFor(el),
      href: detailHrefFor(el),
      index: index,
      text: text.slice(0, 500),
      current: hasAny(text, currentMarkers),
      signed_out: hasAny(text, signedOutMarkers),
    };
  });

  const pageText = document.body ? (document.body.innerText || '') : '';
  const hasRows = rows.length > 0;
  const saysReady = hasAny(pageText, readyMarkers);
  const saysEmpty = hasAny(pageText, emptyMarkers);
  return { ready: hasRows || (saysReady && saysEmpty), rows: rows };
})()
"""
)


def _device_list_rows(page) -> dict:
    """读取设备列表行。返回 ``{"ready": bool, "rows": [...]}``。"""
    if not hasattr(page, "run_js"):
        return {"ready": False, "rows": []}
    script = (
        _JS_LIST_DEVICES.replace("__CURRENT__", json.dumps(list(_CURRENT_MARKERS)))
        .replace("__SIGNED_OUT__", json.dumps(list(_SIGNED_OUT_MARKERS)))
        .replace("__READY__", json.dumps(list(_DEVICE_LIST_READY_MARKERS)))
        .replace("__EMPTY__", json.dumps(list(_NO_OTHER_DEVICES_MARKERS)))
    )
    try:
        raw = page.run_js(script)
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[signout-others] 读取设备列表失败: %s", exc)
        return {"ready": False, "rows": []}
    if not isinstance(raw, dict):
        return {"ready": False, "rows": []}
    rows = []
    for index, item in enumerate(raw.get("rows") or []):
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")
        rows.append(
            {
                "id": str(item.get("id") or ""),
                "href": str(item.get("href") or ""),
                "index": index,
                "text": text[:500],
                "current": bool(item.get("current")) or _contains_any(text, _CURRENT_MARKERS),
                "signed_out": bool(item.get("signed_out")) or _contains_any(text, _SIGNED_OUT_MARKERS),
            }
        )
    return {"ready": bool(raw.get("ready")), "rows": rows}


_JS_MARK_DEVICE_ROW = (
    "/* accops-signout-row-target */ return (() => {\n"
    + _JS_DEVICE_ROWS_HELPER
    + r"""
  for (const el of document.querySelectorAll('[data-accops-signout-row]')) {
    el.removeAttribute('data-accops-signout-row');
  }
  const targetId = __DEVICE_ID__;
  const targetHref = __ROW_HREF__;
  const targetText = __ROW_TEXT__;
  const targetIndex = __ROW_INDEX__;
  const matchesIdentity = (el) => {
    const id = deviceIdFor(el);
    const href = detailHrefFor(el);
    if (targetId && id !== targetId) return false;
    if (targetHref && href !== targetHref) return false;
    return true;
  };
  let target = null;
  // 同一电脑分组内可能有多条会话，且部分会话共用 data-device-id。扫描与点击
  // 使用完全相同的候选集合，优先按原序号定位，再用详情链接、设备 ID 和文本复核。
  if (
    targetIndex >= 0
    && targetIndex < source.length
    && matchesIdentity(source[targetIndex])
    && (!targetText || rowText(source[targetIndex]).slice(0, 500) === targetText)
  ) {
    target = source[targetIndex];
  }
  if (!target && (targetId || targetHref)) {
    const matches = source.filter(matchesIdentity);
    target = matches.find((el) => rowText(el).slice(0, 500) === targetText) || matches[0] || null;
  }
  if (!target && !targetId && !targetHref && targetIndex >= 0 && targetIndex < source.length) {
    target = source[targetIndex];
  }
  if (!target) return false;
  target.setAttribute('data-accops-signout-row', '1');
  target.scrollIntoView({ block: 'center', inline: 'center' });
  return true;
})()
"""
)


def _click_device_row(page, row: dict) -> bool:
    """点击设备列表中的指定行，优先使用浏览器真实点击。"""
    script = (
        _JS_MARK_DEVICE_ROW.replace("__DEVICE_ID__", json.dumps(row.get("id") or ""))
        .replace("__ROW_HREF__", json.dumps(row.get("href") or ""))
        .replace("__ROW_TEXT__", json.dumps(row.get("text") or ""))
        .replace("__ROW_INDEX__", str(int(row.get("index", -1))))
    )
    try:
        marked = bool(page.run_js(script))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[signout-others] 标记设备行失败: %s", exc)
        marked = False
    if not marked:
        return False
    ele = safe_ele(page, 'css:[data-accops-signout-row="1"]', timeout=1.5, retries=1)
    if ele and safe_click(ele, page=page):
        return True
    try:
        return bool(
            page.run_js(
                "return (() => { const el = document.querySelector('[data-accops-signout-row=\\\"1\\\"]'); "
                "if (el) { el.click(); return true; } return false; })()"
            )
        )
    except CancelledError:
        raise
    except Exception:
        check_active_cancel()
        return False


_JS_HAS_SIGN_OUT_BUTTON = (
    "/* accops-signout-has-button */ return (() => {\n"
    + _JS_HELPERS
    + r"""
  const labels = __LABELS__;
  const excludes = __EXCLUDES__;
  const buttons = Array.from(
    document.querySelectorAll('button, [role="button"], input[type="submit"]')
  ).filter(isVisible);
  return buttons.some((el) => {
    const text = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
    if (!text) return false;
    if (excludes.some((x) => text.includes(norm(x)))) return false;
    return labels.some((label) => {
      const l = norm(label);
      return text === l || text.includes(l);
    });
  });
})()
"""
)


def _has_signout_button(page) -> bool:
    script = _JS_HAS_SIGN_OUT_BUTTON.replace(
        "__LABELS__", json.dumps([_norm(label) for label in _SIGN_OUT_LABELS])
    ).replace("__EXCLUDES__", json.dumps([_norm(label) for label in _SIGN_OUT_EXCLUDES]))
    try:
        return bool(page.run_js(script))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[signout-others] 检测 Sign out 按钮失败: %s", exc)
        return False


def _click_signout_button(page) -> bool:
    """在当前可见弹窗内优先点击 Sign out，避开“退出所有设备”等危险入口。"""
    return _click_button(page, _SIGN_OUT_LABELS, exclude=_SIGN_OUT_EXCLUDES, timeout=1.5)


def _click_manage_all_devices(page) -> bool:
    """在 Security 页点击 Google 原生的 Manage all devices 入口。"""
    if _click_button(page, _MANAGE_DEVICE_LABELS, timeout=2.0):
        return True
    # 某些语言版本的可访问名称不含 Manage 字样，回退到第一个可见的
    # device-activity 链接（Google 会给它带上正确的 continue 参数）。
    if not hasattr(page, "run_js"):
        return False
    try:
        return bool(
            page.run_js(
                "return (() => { const links = Array.from("
                "document.querySelectorAll('a[href*=\"device-activity\"]')).filter((el) => { "
                "const style = window.getComputedStyle(el); const rect = el.getBoundingClientRect(); "
                "return style.display !== 'none' && style.visibility !== 'hidden' && rect.width > 8 && rect.height > 8; "
                "}); if (!links.length) return false; links[0].click(); return true; })()"
            )
        )
    except CancelledError:
        raise
    except Exception:
        check_active_cancel()
        return False


def _wait_device_list(page, tracker: StepTracker, timeout: float = LIST_READY_TIMEOUT) -> dict:
    """等待设备列表加载；返回 ready / auth / bad_request / timeout。"""
    attempts = max(1, int(timeout / POLL_SECONDS))
    for _ in range(attempts):
        check_active_cancel()
        screen = _read_screen(page)
        if screen["host"] == "accounts.google.com":
            return {"status": "auth", "rows": []}
        if _is_bad_request_page(screen):
            return {"status": "bad_request", "rows": []}
        if screen["host"] == "myaccount.google.com" and "device-activity" in screen["path"]:
            info = _device_list_rows(page)
            if info.get("ready"):
                return {"status": "ready", "rows": info.get("rows") or []}
        _sleep_cancellable(POLL_SECONDS)
    return {"status": "timeout", "rows": []}


def _wait_detail_state(page, timeout: float = DETAIL_READY_TIMEOUT) -> str:
    """识别设备详情页：current / signed_out / action / auth / bad_request / loading。"""
    attempts = max(1, int(timeout / POLL_SECONDS))
    list_confirmations = 0
    detail_confirmations = 0
    list_polls_needed = min(LIST_CONFIRM_POLLS, attempts)
    detail_polls_needed = min(DETAIL_CONFIRM_POLLS, attempts)
    for attempt in range(attempts):
        check_active_cancel()
        screen = _read_screen(page)
        if screen["host"] == "accounts.google.com":
            return "auth"
        if _is_bad_request_page(screen):
            return "bad_request"
        if not (screen["host"] == "myaccount.google.com" and _is_device_detail_path(screen["path"])):
            if screen["host"] == "myaccount.google.com" and screen["path"].rstrip("/") == "/device-activity":
                list_confirmations += 1
                if list_confirmations >= list_polls_needed:
                    return "list"
            else:
                list_confirmations = 0
            detail_confirmations = 0
            # 还没跳到详情页（或已回到设备列表）：继续等待，避免把列表页的
            # "Your current session" 误判成详情页状态。
            _sleep_cancellable(POLL_SECONDS)
            continue
        detail_confirmations += 1
        if detail_confirmations < detail_polls_needed:
            _sleep_cancellable(POLL_SECONDS)
            continue
        if _contains_any(screen["combined_l"], _SIGNED_OUT_MARKERS):
            return "signed_out"
        if _contains_any(screen["combined_l"], _CURRENT_MARKERS):
            return "current"
        if _has_signout_button(page):
            return "action"
        # 兜底：部分页面把状态放在 aria-label / title / shadow DOM 里，innerText 读不到。
        if attempt % 4 == 0:
            probe = _read_detail_status_text(page)
            if probe:
                if _is_bad_request_text(probe):
                    return "bad_request"
                if _contains_any(probe, _SIGNED_OUT_MARKERS):
                    return "signed_out"
                if _contains_any(probe, _CURRENT_MARKERS):
                    return "current"
        _sleep_cancellable(POLL_SECONDS)
    return "loading"


def _wait_after_signout(page, timeout: float = SIGN_OUT_SETTLE_TIMEOUT) -> str:
    """等待确认弹窗关闭并确认 Google 已完成登出。"""
    attempts = max(1, int(timeout / POLL_SECONDS))
    for _ in range(attempts):
        check_active_cancel()
        screen = _read_screen(page)
        if screen["host"] == "accounts.google.com":
            return "auth"
        if _is_bad_request_page(screen):
            return "bad_request"
        if _contains_any(screen["combined_l"], _SIGNED_OUT_MARKERS):
            return "done"
        if screen["host"] == "myaccount.google.com" and "device-activity" in screen["path"]:
            # 列表路径包含详情页；当弹窗关闭且原本 Sign out 入口消失时才算完成。
            if not screen["has_dialog"] and not _has_signout_button(page):
                return "done"
        if not screen["has_dialog"] and not _has_signout_button(page):
            # 部分版本会直接收起详情页并停留在空白占位，这里要求 URL 已经变化。
            if screen["path"].rstrip("/") == "/device-activity":
                return "done"
        _sleep_cancellable(POLL_SECONDS)
    return "timeout"


def _sign_out_detail(page) -> str:
    """在单个非当前设备详情页完成 Sign out + 确认。"""
    for _ in range(2):
        if not _has_signout_button(page):
            return "no_action"
        if not _click_signout_button(page):
            _sleep_cancellable(POLL_SECONDS)
            continue

        # 先等确认弹窗。部分版本点击后直接登出并返回列表。
        dialog_seen = False
        for _ in range(max(1, int(DETAIL_READY_TIMEOUT / POLL_SECONDS))):
            check_active_cancel()
            screen = _read_screen(page)
            if screen["host"] == "accounts.google.com":
                return "auth"
            if _is_bad_request_page(screen):
                return "bad_request"
            if screen["has_dialog"] and _contains_any(screen["dialog_text"], _SIGN_OUT_LABELS):
                dialog_seen = True
                break
            if _contains_any(screen["combined_l"], _SIGNED_OUT_MARKERS):
                return "done"
            if screen["host"] == "myaccount.google.com":
                path = screen["path"].rstrip("/")
                if path and not path.endswith("device-activity") and "device-activity" in path:
                    # 仍停留在详情页，继续等确认弹窗。
                    _sleep_cancellable(POLL_SECONDS)
                    continue
                if path == "/device-activity" and not _has_signout_button(page):
                    return "done"
            _sleep_cancellable(POLL_SECONDS)

        if dialog_seen:
            if not _click_signout_button(page):
                _sleep_cancellable(POLL_SECONDS)
                continue
            return _wait_after_signout(page)

        # 没有确认弹窗但页面已经稳定，不把一次空点击当成功。
        state = _wait_detail_state(page, timeout=2.0)
        if state in ("signed_out", "list"):
            return "done"
        if state == "auth":
            return "auth"
        if state == "bad_request":
            return "bad_request"
    return "timeout"


def _open_device_list(
    page,
    *,
    email: str,
    current_password: str,
    totp_secret: str,
    recovery_email: str,
    tracker: StepTracker,
    cancel_token=None,
) -> tuple[dict | None, AutomationResult | None]:
    """完成登录态准备并打开设备列表，必要时处理 Google 重验证/人机验证。"""
    for attempt in range(MAX_REAUTH_ATTEMPTS):
        check_active_cancel()
        if cancel_token:
            cancel_token.check()

        screen = _read_screen(page)
        on_device_list = (
            screen["host"] == "myaccount.google.com"
            and "device-activity" in screen["path"]
            and not _is_device_detail_path(screen["path"])
            and not _is_bad_request_page(screen)
        )
        if on_device_list:
            if _needs_url_cleanup(screen["url"]):
                tracker.step(
                    "清理设备列表链接",
                    "info",
                    "设备列表链接含嵌套 continue 参数，先重新载入干净列表",
                )
                safe_navigate(
                    page,
                    with_google_hl(GOOGLE_DEVICE_ACTIVITY_URL),
                    timeout=30.0,
                    min_wait=1.0,
                )
                cleaned = _wait_device_list(page, tracker)
                if cleaned["status"] == "ready":
                    tracker.step("到达设备管理页", "ok", "已读取当前会话与其他设备")
                    return cleaned, None
                continue
            existing = _wait_device_list(page, tracker, timeout=3.0)
            if existing["status"] == "ready":
                tracker.step("到达设备管理页", "ok", "已读取当前会话与其他设备")
                return existing, None

        authenticated_here = screen["host"] == "myaccount.google.com"
        if not authenticated_here:
            ready = _ensure_ready_for_rebind(
                page,
                email=email,
                current_password=current_password,
                totp_secret=totp_secret,
                recovery_email=recovery_email,
                tracker=tracker,
                cancel_token=cancel_token,
                resume_action=SIGNOUT_OTHER_DEVICES_ACTION,
                task_label=SIGNOUT_TASK_LABEL,
                ready_path_prefixes=("/device-activity",),
            )
            if ready is not None:
                return None, ready

        screen = _read_screen(page)
        if not (screen["host"] == "myaccount.google.com" and screen["path"].startswith("/security")):
            tracker.step("打开 Google 安全设置页", "info", "myaccount.google.com/security")
            safe_navigate(
                page,
                with_google_hl("https://myaccount.google.com/security"),
                timeout=30.0,
                min_wait=1.0,
            )

        tracker.step("打开 Google 设备管理页", "info", "点击 Manage all devices")
        clicked = _click_manage_all_devices(page)
        if not clicked:
            # 页面慢加载时刷新安全设置页再找一次，最后才直接打开干净的设备列表 URL。
            safe_navigate(
                page,
                with_google_hl("https://myaccount.google.com/security"),
                timeout=30.0,
                min_wait=1.5,
            )
            clicked = _click_manage_all_devices(page)
        if not clicked:
            safe_navigate(
                page,
                with_google_hl(GOOGLE_DEVICE_ACTIVITY_URL),
                timeout=30.0,
                min_wait=1.2,
            )
        wait_result = _wait_device_list(page, tracker)
        if wait_result["status"] == "ready":
            tracker.step("到达设备管理页", "ok", "已读取当前会话与其他设备")
            return wait_result, None
        if wait_result["status"] == "bad_request":
            tracker.step(
                "设备列表返回 400，清理链接重试",
                "info",
                "去掉嵌套 continue 参数后重新载入设备列表",
            )
            safe_navigate(
                page,
                with_google_hl(GOOGLE_DEVICE_ACTIVITY_URL),
                timeout=30.0,
                min_wait=1.0,
            )
            wait_result = _wait_device_list(page, tracker)
            if wait_result["status"] == "ready":
                tracker.step("到达设备管理页", "ok", "已读取当前会话与其他设备")
                return wait_result, None

        if wait_result["status"] == "auth":
            ready = _ensure_ready_for_rebind(
                page,
                email=email,
                current_password=current_password,
                totp_secret=totp_secret,
                recovery_email=recovery_email,
                tracker=tracker,
                cancel_token=cancel_token,
                resume_action=SIGNOUT_OTHER_DEVICES_ACTION,
                task_label=SIGNOUT_TASK_LABEL,
                ready_path_prefixes=("/device-activity",),
            )
            if ready is not None:
                return None, ready
            continue

        # 页面还在慢加载时再等一轮；仍无设备列表则要求人工检查。
        if attempt + 1 >= MAX_REAUTH_ATTEMPTS:
            break
        _sleep_cancellable(1.0)

    clean_url = _read_screen(page)["url"]
    return None, tracker.result(
        False,
        "Google 设备列表未能加载，请打开远程桌面 (noVNC) 检查网络或页面后重试",
        step="device_list",
        extra={
            "needs_manual": False,
            "current_url": clean_url,
            "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
        },
        error_code=ErrorCode.NETWORK_ERROR,
    )


def _complete_device_reauth(
    page,
    *,
    email: str,
    current_password: str,
    totp_secret: str,
    recovery_email: str,
    tracker: StepTracker,
    cancel_token=None,
) -> AutomationResult | None:
    """完成进入设备详情时出现的 Google 重验证，并回到原详情页。"""
    return _ensure_ready_for_rebind(
        page,
        email=email,
        current_password=current_password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        tracker=tracker,
        cancel_token=cancel_token,
        resume_action=SIGNOUT_OTHER_DEVICES_ACTION,
        task_label=SIGNOUT_TASK_LABEL,
        ready_path_prefixes=("/device-activity",),
    )


def signout_other_devices_sync(
    page,
    *,
    email: str,
    current_password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """逐个登出除当前会话外的活跃设备，保留本机登录状态。"""
    tracker = StepTracker(SIGNOUT_OTHER_DEVICES_ACTION, on_step)
    started_at = time.monotonic()
    deadline = started_at + MAX_TOTAL_SECONDS
    signed_out_count = 0
    ignored_current_rows: set[str] = set()
    no_progress_rounds = 0
    # 详情页加载失败（400 Bad Request / 超时）的重试状态：按设备签名计数，
    # 连续失败达到上限后先跳过该设备，处理完其他设备后再整轮重试。
    detail_failures: dict[str, int] = {}
    skipped_devices: set[str] = set()
    detail_retry_passes = 0
    clean_detail_tried: set[str] = set()

    def _row_signature(row: dict) -> str:
        # 不包含 index：登出任意一条会话后列表都会重排。详情链接与文本在刷新后
        # 保持稳定，可在分组页中可靠追踪当前会话并识别剩余的每一条子会话。
        return (
            f"{row.get('id') or 'no-id'}|"
            f"{row.get('href') or 'no-href'}|"
            f"{_norm(row.get('text') or '')[:300]}"
        )

    def _device_key(row: dict) -> str:
        # 详情页重试计数用的稳定键：只取设备 ID 与详情路径，忽略会随跳转变化的
        # query（嵌套 continue）和可能随时间变化的 “Last activity” 文案。
        href = str(row.get("href") or "")
        path = ""
        if href:
            try:
                path = urlsplit(href).path
            except ValueError:
                path = ""
        key = f"{row.get('id') or ''}|{path or href}"
        return key if key != "|" else _row_signature(row)

    try:
        if cancel_token:
            cancel_token.check()
        check_active_cancel()
        tracker.step("检查 Google 账号登录态", "info", "准备进入设备管理页")

        list_result, failure = _open_device_list(
            page,
            email=email,
            current_password=current_password,
            totp_secret=totp_secret,
            recovery_email=recovery_email,
            tracker=tracker,
            cancel_token=cancel_token,
        )
        if failure is not None:
            return failure
        assert list_result is not None

        for _ in range(MAX_LOOP_ITERATIONS):
            if time.monotonic() >= deadline:
                return tracker.result(
                    False,
                    f"登出其他设备超时，已完成 {signed_out_count} 台，请稍后重试",
                    step="timeout",
                    extra={
                        "needs_manual": False,
                        "current_url": _read_screen(page)["url"],
                        "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
                    },
                )
            if cancel_token:
                cancel_token.check()
            check_active_cancel()

            rows = list_result.get("rows") or []
            current_rows = [row for row in rows if row.get("current")]
            active_rows = [row for row in rows if not row.get("signed_out")]
            if current_rows:
                tracker.step("保留当前设备会话", "skip", "当前会话不会被登出")

            candidates = [
                row
                for row in active_rows
                if not row.get("current")
                and _row_signature(row) not in ignored_current_rows
                and _device_key(row) not in skipped_devices
            ]
            active_signatures = {_row_signature(row) for row in candidates}

            if not candidates:
                skipped_active = [
                    row
                    for row in active_rows
                    if not row.get("current")
                    and _row_signature(row) not in ignored_current_rows
                    and _device_key(row) in skipped_devices
                ]
                if skipped_active:
                    if detail_retry_passes < MAX_DETAIL_RETRY_PASSES and time.monotonic() < deadline:
                        detail_retry_passes += 1
                        skipped_devices.clear()
                        detail_failures.clear()
                        clean_detail_tried.clear()
                        tracker.step(
                            "重试加载失败的设备",
                            "info",
                            f"第 {detail_retry_passes} 轮重试 {len(skipped_active)} 台详情页加载失败的设备",
                        )
                        continue
                    return tracker.result(
                        False,
                        f"仍有 {len(skipped_active)} 台设备详情页加载失败（400/超时），"
                        f"已重试 {detail_retry_passes} 轮，请稍后重试",
                        step="device_detail",
                        extra={
                            "needs_manual": False,
                            "current_url": _read_screen(page)["url"],
                            "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
                        },
                        error_code=ErrorCode.NETWORK_ERROR,
                    )
                identified_current = bool(current_rows) or any(
                    _row_signature(row) in ignored_current_rows for row in active_rows
                )
                if identified_current or _contains_any(
                    " ".join(row.get("text") or "" for row in rows), _NO_OTHER_DEVICES_MARKERS
                ):
                    tracker.step(
                        "复核其他设备状态",
                        "ok",
                        "除当前会话外，没有仍处于活跃状态的其他设备",
                    )
                    message = (
                        f"已登出 {signed_out_count} 台其他设备，当前会话保持登录"
                        if signed_out_count
                        else "没有需要登出的其他活跃设备，当前会话保持登录"
                    )
                    return tracker.result(
                        True,
                        message,
                        step="signout_others",
                        extra={"signed_out_count": signed_out_count, "current_session_kept": True},
                    )
                # 行数存在但没有任何当前会话标记：可能标记尚未渲染，刷新列表确认一次。
                new_result, failure = _open_device_list(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=totp_secret,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                )
                if failure is not None:
                    return failure
                assert new_result is not None
                if {_row_signature(row) for row in new_result.get("rows") or []} == {
                    _row_signature(row) for row in rows
                }:
                    return tracker.result(
                        False,
                        "无法可靠识别当前会话，为避免误登出本机已停止操作",
                        step="verify_current_session",
                        extra={
                            "needs_manual": True,
                            "current_url": _read_screen(page)["url"],
                            "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
                        },
                        error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                    )
                list_result = new_result
                continue

            target = candidates[0]
            tracker.step(
                "打开其他设备",
                "info",
                f"正在检查第 {signed_out_count + 1} 台；只处理非当前会话",
            )
            target_href = str(target.get("href") or "")
            clean_detail_url = _clean_detail_url(target_href)
            opened_via_clean = False
            # 列表中的详情链接可能已经携带多层 continue；提前去掉 query，
            # 避免点击后直接落入 Google 的 400 Bad Request 页面。
            if clean_detail_url and _needs_url_cleanup(target_href):
                tracker.step(
                    "清理详情页链接",
                    "info",
                    "详情链接含嵌套 continue 参数，直接打开清理后的详情页",
                )
                safe_navigate(page, clean_detail_url, timeout=30.0, min_wait=1.0)
                opened_via_clean = True
            elif not _click_device_row(page, target):
                return tracker.result(
                    False,
                    "无法打开其他设备详情页，请稍后重试",
                    step="open_device",
                    extra={
                        "needs_manual": False,
                        "current_url": _read_screen(page)["url"],
                        "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
                    },
                )
            wait_page_stable(page, timeout=8)
            detail_state = _wait_detail_state(page)

            # 400 Bad Request 通常是详情链接里的嵌套 continue 参数被 Google 判为 malformed；
            # 先尝试去掉 query 直接打开干净的详情 URL，再决定是否回列表重试。
            if detail_state == "bad_request":
                target_sig = _device_key(target)
                clean_url = clean_detail_url
                if (
                    clean_url
                    and not opened_via_clean
                    and target_sig not in clean_detail_tried
                ):
                    clean_detail_tried.add(target_sig)
                    tracker.step(
                        "清理详情页链接后重试",
                        "info",
                        "详情页返回 400，去掉嵌套 continue 参数后重新打开",
                    )
                    safe_navigate(page, clean_url, timeout=30.0, min_wait=1.0)
                    wait_page_stable(page, timeout=8)
                    detail_state = _wait_detail_state(page)

            if detail_state == "list":
                tracker.step("返回设备列表", "info", "详情页已跳回设备列表，重新读取未登出设备")

            if detail_state == "auth":
                reauth_failure = _complete_device_reauth(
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
                detail_state = _wait_detail_state(page, timeout=10.0)
                if detail_state in ("auth", "loading", "bad_request", "list"):
                    tracker.step(
                        "重新读取设备列表",
                        "info",
                        "重验证完成后未保留设备详情页，返回列表继续",
                    )
                    list_result, failure = _open_device_list(
                        page,
                        email=email,
                        current_password=current_password,
                        totp_secret=totp_secret,
                        recovery_email=recovery_email,
                        tracker=tracker,
                        cancel_token=cancel_token,
                    )
                    if failure is not None:
                        return failure
                    assert list_result is not None
                    continue
            if detail_state == "current":
                ignored_current_rows.add(_row_signature(target))
                tracker.step("跳过当前会话", "skip", "详情页确认该设备就是当前会话")
                list_result, failure = _open_device_list(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=totp_secret,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                )
                if failure is not None:
                    return failure
                assert list_result is not None
                continue
            if detail_state in ("bad_request", "loading", "list"):
                # 400 Bad Request / 加载超时 / 点击后仍停留在列表都是临时失败：
                # 回到设备列表重新定位未登出设备，不能当成“需要人工验证”，
                # 也不能反复卡在同一台设备而饿死其他设备。
                target_sig = _device_key(target)
                detail_failures[target_sig] = detail_failures.get(target_sig, 0) + 1
                if detail_failures[target_sig] >= MAX_DETAIL_FAILURES:
                    skipped_devices.add(target_sig)
                    tracker.step(
                        "跳过加载失败的设备",
                        "info",
                        f"该设备详情页连续 {detail_failures[target_sig]} 次加载失败（400/超时/未打开），先处理其他设备",
                    )
                else:
                    reason = {
                        "bad_request": "返回 400 Bad Request",
                        "loading": "加载超时",
                        "list": "点击后仍停留在设备列表",
                    }[detail_state]
                    tracker.step(
                        "设备详情页加载失败，返回列表重试",
                        "info",
                        f"详情页{reason}，回到设备列表重新定位未登出设备（第 {detail_failures[target_sig]} 次）",
                    )
                list_result, failure = _open_device_list(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=totp_secret,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                )
                if failure is not None:
                    return failure
                assert list_result is not None
                continue

            if detail_state == "action":
                outcome = _sign_out_detail(page)
            else:
                # signed_out：详情页已显示 Signed out，直接按已登出处理
                outcome = "done"

            if outcome == "auth":
                list_result, failure = _open_device_list(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=totp_secret,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                )
                if failure is not None:
                    return failure
                assert list_result is not None
                continue
            if outcome != "done":
                # 未确认登出（弹窗未出现/页面未刷新）：回设备列表重新定位后重试，不直接判人工验证。
                target_sig = _device_key(target)
                detail_failures[target_sig] = detail_failures.get(target_sig, 0) + 1
                if detail_failures[target_sig] >= MAX_DETAIL_FAILURES:
                    skipped_devices.add(target_sig)
                    tracker.step(
                        "跳过未确认登出的设备",
                        "info",
                        f"该设备连续 {detail_failures[target_sig]} 次未确认登出，先处理其他设备",
                    )
                else:
                    tracker.step(
                        "未确认登出，返回列表重试",
                        "info",
                        f"Google 未确认该设备已登出，回到设备列表重新定位后重试（第 {detail_failures[target_sig]} 次）",
                    )
                list_result, failure = _open_device_list(
                    page,
                    email=email,
                    current_password=current_password,
                    totp_secret=totp_secret,
                    recovery_email=recovery_email,
                    tracker=tracker,
                    cancel_token=cancel_token,
                )
                if failure is not None:
                    return failure
                assert list_result is not None
                continue

            signed_out_count += 1
            detail_failures.pop(_device_key(target), None)
            tracker.step(
                "登出其他设备",
                "ok",
                f"已完成第 {signed_out_count} 台设备的登出确认",
            )

            list_result, failure = _open_device_list(
                page,
                email=email,
                current_password=current_password,
                totp_secret=totp_secret,
                recovery_email=recovery_email,
                tracker=tracker,
                cancel_token=cancel_token,
            )
            if failure is not None:
                return failure
            assert list_result is not None

            refreshed_rows = list_result.get("rows") or []
            refreshed_active = {
                _row_signature(row)
                for row in refreshed_rows
                if not row.get("signed_out")
                and not row.get("current")
                and _row_signature(row) not in ignored_current_rows
            }
            if len(refreshed_active) >= len(active_signatures):
                no_progress_rounds += 1
            else:
                no_progress_rounds = 0

            if no_progress_rounds >= MAX_NO_PROGRESS:
                return tracker.result(
                    False,
                    "设备在登出后仍显示为活跃会话，已停止操作以避免重复点击",
                    step="verify_signout",
                    extra={
                        "needs_manual": False,
                        "current_url": _read_screen(page)["url"],
                        "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
                    },
                )

        return tracker.result(
            False,
            f"达到单次处理上限，已登出 {signed_out_count} 台，请稍后重试",
            step="limit",
            extra={
                "needs_manual": False,
                "current_url": _read_screen(page)["url"],
                "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
            },
        )
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.exception("[signout-others] 自动化异常")
        return tracker.result(
            False,
            f"登出其他设备异常: {exc}",
            step="exception",
            extra={
                "needs_manual": False,
                "current_url": _read_screen(page)["url"],
                "resume_action": SIGNOUT_OTHER_DEVICES_ACTION,
            },
        )
