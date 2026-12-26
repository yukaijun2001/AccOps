"""Google reCAPTCHA 自动打码（noCaptcha.io）。

仅在系统设置开启且配置 User-Token 时启用；任何识别、请求或回填失败都返回
``False``，由现有自动化流程继续按原逻辑进入远程桌面人工接管。
"""
from __future__ import annotations

import html
import json
import logging
import re
import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

import httpx

from services import runtime_config
from services.cancellation import (
    CancelledError,
    check_active_cancel,
    register_httpx_client_cancel,
    sleep_active_cancel,
)

logger = logging.getLogger(__name__)

NOCAPTCHA_UNIVERSAL_URL = "https://api.nocaptcha.io/api/wanda/recaptcha/universal"
NOCAPTCHA_ENTERPRISE_URL = "https://api.nocaptcha.io/api/wanda/recaptcha/enterprise"

NOCAPTCHA_SOLVE_TIMEOUT_SECONDS = 50.0
# 服务端最多会花 solve timeout 解题；客户端必须再多留出网络传输和响应解析时间。
# 两者以前共用 50 秒，恰好卡在边界时客户端会先抛 ReadTimeout，导致已经完成的
# noCaptcha 任务也被误判为失败。
NOCAPTCHA_HTTP_TIMEOUT_SECONDS = 75.0
NOCAPTCHA_REQUEST_ATTEMPTS = 3
NOCAPTCHA_RETRY_DELAY_SECONDS = 1.0
NOCAPTCHA_SOLVE_WAIT_SECONDS = 15.0
NOCAPTCHA_PROBE_WAIT_SECONDS = 4.0
NOCAPTCHA_STABLE_LEAVE_SECONDS = 2.0
NOCAPTCHA_MAX_CONCURRENCY = 2

# noCaptcha 的额度通常按账号限制并发。浏览器任务可以不限并发，但真正发往打码
# 服务的请求必须走独立闸门，否则同一瞬间的请求只会成批返回“请求出错”。
_nocaptcha_request_semaphore = threading.BoundedSemaphore(NOCAPTCHA_MAX_CONCURRENCY)

StepCallback = Callable[[str, str, str], None]

# Google 的 challenge 在 token 被服务端拒绝后会进入不可复用的错误态。继续向同一
# widget 注入新 token 既不会通过，也会让上游请求成串重复。失败记录按当前挑战会话
# 的 ``s`` 值隔离；刷新页面拿到新的 ``s`` 后会自动允许重新尝试。
NOCAPTCHA_REJECTED_WIDGET_TTL_SECONDS = 120.0
_solve_flight_lock = threading.Lock()
_solve_flights: dict[tuple[str, str, str, str, str], _SolveFlight] = {}
_rejected_widgets: dict[tuple[str, str, str, str, str], float] = {}


class _NoCaptchaTransientError(ValueError):
    """noCaptcha 临时故障，可安全重试；认证/余额等业务错误禁止重试。"""


@dataclass(frozen=True)
class RecaptchaChallenge:
    sitekey: str
    size: str
    enterprise: bool
    action: str
    title: str
    referer: str
    user_agent: str = ""
    hl: str = ""
    sa: str = ""
    s: str = ""


@dataclass(frozen=True)
class NoCaptchaToken:
    token: str
    request_id: str = ""
    cost: str = ""
    user_agent: str = ""
    sec_ch_ua: str = ""


@dataclass
class _SolveFlight:
    done: threading.Event = field(default_factory=threading.Event)
    result: bool = False


_PROBE_PAGE_JS = r"""
return (function() {
  function text(v) {
    return String(v == null ? '' : v).trim();
  }
  function parse(raw) {
    try { return new URL(String(raw || ''), window.location.href); }
    catch (_) { return null; }
  }
  function actionFromText(raw) {
    const hay = String(raw || '');
    const patterns = [
      /grecaptcha(?:\s*\.\s*enterprise)?\s*\.\s*execute\s*\([^;]{0,1800}?action\s*:\s*['"]([^'"]+)['"]/i
    ];
    for (const pattern of patterns) {
      const m = hay.match(pattern);
      if (m && m[1]) return text(m[1]);
    }
    return '';
  }
  function configString(root, names) {
    if (!root) return '';
    const wanted = new Set(names.map((v) => String(v).toLowerCase()));
    const seen = new Set();
    const queue = [{value: root, depth: 0}];
    let visited = 0;
    while (queue.length && visited < 500) {
      const item = queue.shift();
      const obj = item.value;
      if (!obj || typeof obj !== 'object' || seen.has(obj) || item.depth > 6) continue;
      seen.add(obj);
      visited += 1;
      let keys = [];
      try { keys = Object.keys(obj); } catch (_) {}
      for (const key of keys) {
        let value;
        try { value = obj[key]; } catch (_) { continue; }
        if (wanted.has(String(key).toLowerCase()) && typeof value === 'string') {
          const clean = text(value);
          if (clean) return clean;
        } else if (value && typeof value === 'object') {
          const tag = Object.prototype.toString.call(value);
          if (tag === '[object Object]' || tag === '[object Array]') {
            queue.push({value, depth: item.depth + 1});
          }
        }
      }
    }
    return '';
  }

  let frames = [];
  try { frames = Array.from(document.querySelectorAll('iframe')); } catch (_) {}
  let picked = null;
  for (const frame of frames) {
    const src = frame.src || frame.getAttribute('src') || '';
    if (!/recaptcha/i.test(src)) continue;
    const u = parse(src);
    if (!u) continue;
    const k = text(u.searchParams.get('k'));
    const isAnchor = /\/recaptcha\/(?:enterprise\/)?anchor/i.test(u.pathname || '');
    const item = {
      sitekey: k,
      size: text(u.searchParams.get('size')),
      action: text(u.searchParams.get('action')),
      hl: text(u.searchParams.get('hl')),
      sa: text(u.searchParams.get('sa')),
      s: text(u.searchParams.get('s')),
      enterprise: /\/recaptcha\/enterprise\//i.test(u.pathname || '') || /enterprise/i.test(src),
      title: text(document.title),
      user_agent: text(navigator.userAgent),
      present: true,
      rank: isAnchor && k ? 2 : (k ? 1 : 0)
    };
    if (!picked || item.rank > picked.rank) picked = item;
  }

  if (!picked) {
    let widget = null;
    try { widget = document.querySelector('[data-sitekey]'); } catch (_) {}
    if (widget) {
      const dataSize = text(widget.getAttribute('data-size'));
      picked = {
        sitekey: text(widget.getAttribute('data-sitekey')),
        size: dataSize,
        action: text(widget.getAttribute('data-action')),
        enterprise: false,
        title: text(document.title),
        user_agent: text(navigator.userAgent),
        present: true,
        rank: 1
      };
    }
  }

  const pageHtml = document.documentElement ? document.documentElement.innerHTML : '';
  const visibleText = document.body ? text(document.body.innerText) : '';
  let globalsText = '';
  try {
    globalsText = JSON.stringify(window.___grecaptcha_cfg || {});
  } catch (_) {}

  let detectedSitekey = picked ? text(picked.sitekey) : '';
  let detectedSize = picked ? text(picked.size) : '';
  let detectedAction = picked ? text(picked.action) : '';
  let detectedEnterprise = picked ? Boolean(picked.enterprise) : false;
  if (!detectedSitekey) {
    const render = pageHtml.match(/(?:recaptcha\/enterprise\.js|recaptcha\/api\.js|enterprise\.js)[^"'<>]{0,300}?[?&](?:amp;)?render=([A-Za-z0-9_-]{20,})/i);
    if (render) detectedSitekey = text(render[1]);
  }
  if (!detectedSitekey) {
    const keyMatch = pageHtml.match(/(?:sitekey|siteKey)\s*["']?\s*[:=]\s*["']([A-Za-z0-9_-]{20,})["']/i);
    if (keyMatch) detectedSitekey = text(keyMatch[1]);
  }
  if (!detectedSitekey) {
    detectedSitekey = configString(window.___grecaptcha_cfg, ['sitekey', 'siteKey']);
  }
  if (!detectedAction) {
    detectedAction = configString(window.___grecaptcha_cfg, ['action'])
      || actionFromText(globalsText)
      || actionFromText(pageHtml);
  }
  if (!detectedSize) {
    if (/grecaptcha(?:\s*\.\s*enterprise)?\s*\.\s*execute/i.test(pageHtml + '\n' + globalsText)) {
      detectedSize = 'invisible';
    } else {
      detectedSize = 'normal';
    }
  }
  if (!detectedEnterprise && !picked) {
    detectedEnterprise = /recaptcha\/enterprise|enterprise\.js/i.test(pageHtml);
  }

  const hasCaptchaFrame = frames.some((frame) => /recaptcha/i.test(frame.src || frame.getAttribute('src') || ''));
  const hasCaptchaCopy = /not a robot|robot|验证码|驗證碼|私はロボットではありません/i.test(visibleText);
  return {
    present: Boolean(picked || hasCaptchaFrame || hasCaptchaCopy),
    sitekey: detectedSitekey,
    size: detectedSize,
    action: detectedAction,
    hl: picked ? text(picked.hl) : '',
    sa: picked ? text(picked.sa) : '',
    s: picked ? text(picked.s) : '',
    enterprise: detectedEnterprise,
    title: text(document.title),
    user_agent: text(navigator.userAgent),
    href: text(window.location.href || document.location.href)
  };
})();
"""


_INJECT_TOKEN_JS = r"""
return (function(token, sitekey) {
  const out = {textareas: 0, callbacks: 0, created: false};
  function fire(el) {
    try { el.dispatchEvent(new Event('input', {bubbles: true})); } catch (_) {}
    try { el.dispatchEvent(new Event('change', {bubbles: true})); } catch (_) {}
  }
  let areas = [];
  try {
    areas = Array.from(document.querySelectorAll(
      'textarea[name="g-recaptcha-response"], textarea#g-recaptcha-response, ' +
      'textarea[id^="g-recaptcha-response"], input[name="g-recaptcha-response"]'
    ));
  } catch (_) {}
  if (!areas.length) {
    try {
      const area = document.createElement('textarea');
      area.name = 'g-recaptcha-response';
      area.id = 'g-recaptcha-response';
      area.style.display = 'none';
      document.body.appendChild(area);
      areas = [area];
      out.created = true;
    } catch (_) {}
  }
  for (const area of areas) {
    try {
      area.value = token;
      area.setAttribute('data-accops-nocaptcha', '1');
      fire(area);
      out.textareas += 1;
    } catch (_) {}
  }

  const invoked = new Set();
  function invoke(fn, owner) {
    if (typeof fn !== 'function' || invoked.has(fn)) return;
    invoked.add(fn);
    try {
      fn.call(owner || window, token);
      out.callbacks += 1;
    } catch (_) {}
  }

  let nodes = [];
  try { nodes = Array.from(document.querySelectorAll('[data-callback]')); } catch (_) {}
  for (const node of nodes) {
    const name = String(node.getAttribute('data-callback') || '').trim();
    if (!name) continue;
    try {
      const fn = name.split('.').reduce((obj, key) => obj && obj[key], window);
      invoke(fn);
    } catch (_) {}
  }

  const roots = [];
  try { if (window.___grecaptcha_cfg) roots.push(window.___grecaptcha_cfg); } catch (_) {}
  const seen = new Set();
  let visited = 0;
  function visit(obj, depth) {
    if (!obj || typeof obj !== 'object' || depth > 7 || seen.has(obj) || visited > 600) return;
    seen.add(obj);
    visited += 1;
    let keys = [];
    try { keys = Object.keys(obj); } catch (_) { return; }
    for (const key of keys) {
      let value;
      try { value = obj[key]; } catch (_) { continue; }
      if (/^callback$/i.test(String(key))) {
        if (typeof value === 'function') {
          invoke(value, obj);
        } else if (typeof value === 'string' && value.trim()) {
          try {
            const named = value.trim().split('.').reduce((root, part) => root && root[part], window);
            invoke(named);
          } catch (_) {}
        }
      } else if (value && typeof value === 'object') {
        const tag = Object.prototype.toString.call(value);
        if (tag === '[object Object]' || tag === '[object Array]') visit(value, depth + 1);
      }
    }
  }
  for (const root of roots) visit(root, 0);
  return out;
})(__TOKEN__, __SITEKEY__);
"""


_CLICK_CHALLENGE_JS = r"""
return (function() {
  function norm(v) {
    return String(v || '').replace(/\s+/g, ' ').trim().toLowerCase();
  }
  function visible(el) {
    if (!el || !el.getClientRects || !el.getClientRects().length) return false;
    const r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    if (!r || r.width < 16 || r.height < 12) return false;
    const cs = window.getComputedStyle ? getComputedStyle(el) : null;
    return !(cs && (cs.display === 'none' || cs.visibility === 'hidden' || cs.pointerEvents === 'none'));
  }
  const labels = [
    'next', 'continue', 'verify', 'submit',
    '下一步', '继续', '繼續', '验证', '驗證', '确认', '確認',
    '次へ', '続行', '確認', '다음', '계속', '확인',
    'suivant', 'continuer', 'vérifier',
    'weiter', 'fortfahren', 'bestätigen',
    'siguiente', 'continuar', 'verificar',
    'avanti', 'continua', 'verifica',
    'продолжить', 'подтвердить',
    'التالي', 'متابعة', 'ถัดไป', 'ยืนยัน', 'lanjutkan', 'verifikasi'
  ];
  const excluded = [
    'try another way', 'another way', 'cancel', 'back', 'more options',
    'use another device', 'sign out', 'not now', 'different way',
    '取消', '返回', '另一种方式', '其他方式', '其他验证方式'
  ];
  const candidates = Array.from(document.querySelectorAll(
    'button, [role="button"], input[type="submit"], input[type="button"]'
  )).filter(visible).filter((el) => !el.disabled && el.getAttribute('aria-disabled') !== 'true');
  let best = null;
  let bestScore = -1;
  for (const el of candidates) {
    const label = norm(el.innerText || el.value || el.getAttribute('aria-label') || '');
    if (!label || excluded.some((word) => label.includes(word))) continue;
    let score = -1;
    if (labels.includes(label)) score = 100 - label.length;
    else if (labels.some((word) => label.includes(word))) score = 50 - label.length;
    if (score > bestScore) {
      best = el;
      bestScore = score;
    }
  }
  if (!best) {
    const submit = document.querySelector('button[type="submit"], input[type="submit"]');
    if (submit && visible(submit) && !submit.disabled) best = submit;
  }
  if (!best) return '';
  const label = norm(best.innerText || best.value || best.getAttribute('aria-label') || '');
  try { best.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (_) {}
  try { best.click(); } catch (_) { return ''; }
  return label || 'clicked';
})();
"""


def _emit_step(on_step: StepCallback | None, name: str, status: str, message: str) -> None:
    if on_step is not None:
        try:
            on_step(name, status, message)
        except Exception:
            logger.debug("[nocaptcha] on_step callback failed", exc_info=True)


def _page_identity(page) -> tuple[str, str]:
    """返回当前页面的稳定标识，仅用于进程内单飞与失败会话隔离。"""
    try:
        tab_id = str(getattr(page, "tab_id", "") or "").strip()
    except Exception:
        tab_id = ""
    try:
        address = str(getattr(page, "address", "") or "").strip()
    except Exception:
        address = ""
    if tab_id or address:
        return tab_id, address
    return f"object:{id(page)}", ""


def _widget_key(
    page, challenge: RecaptchaChallenge
) -> tuple[str, str, str, str, str]:
    tab_id, address = _page_identity(page)
    return (
        tab_id,
        address,
        challenge.sitekey,
        challenge.s,
        challenge.referer,
    )


def _prune_rejected_widgets(now: float) -> None:
    expired = [
        key
        for key, rejected_at in _rejected_widgets.items()
        if now - rejected_at >= NOCAPTCHA_REJECTED_WIDGET_TTL_SECONDS
    ]
    for key in expired:
        _rejected_widgets.pop(key, None)


def _mark_widget_rejected(key: tuple[str, str, str, str, str]) -> None:
    now = time.monotonic()
    with _solve_flight_lock:
        _prune_rejected_widgets(now)
        _rejected_widgets[key] = now


def _clear_rejected_widget(key: tuple[str, str, str, str, str]) -> None:
    with _solve_flight_lock:
        _rejected_widgets.pop(key, None)


def is_recaptcha_solver_enabled() -> bool:
    """是否已启用且配置了 noCaptcha User-Token。"""
    return runtime_config.get_bool("nocaptcha_enabled") and bool(
        runtime_config.get_str("nocaptcha_api_key").strip()
    )


def _page_url(page) -> str:
    try:
        return str(page.url or "").strip()
    except Exception:
        return ""


def _probe_page(page) -> dict[str, Any]:
    try:
        raw = page.run_js(_PROBE_PAGE_JS)
    except CancelledError:
        raise
    except Exception:
        logger.debug("[nocaptcha] 页面探测失败", exc_info=True)
        return {}
    if not isinstance(raw, dict):
        return {}
    return raw


def _sitekey_from_html(raw_html: str) -> str:
    if not raw_html:
        return ""
    decoded = html.unescape(raw_html)
    patterns = (
        r"/recaptcha/(?:enterprise/)?anchor\?(?:[^\"'<>]*?&(?:amp;)?)?k=([A-Za-z0-9_-]{20,})",
        r"(?:sitekey|siteKey)[\"']?\s*[:=]\s*[\"']([A-Za-z0-9_-]{20,})[\"']",
        r"(?:recaptcha/(?:enterprise/)?api\.js|enterprise\.js)[^\"'<>]{0,300}?[?&](?:amp;)?render=([A-Za-z0-9_-]{20,})",
    )
    for pattern in patterns:
        match = re.search(pattern, decoded, re.IGNORECASE)
        if match:
            return match.group(1).strip()
    return ""


def _detect_challenge(page) -> RecaptchaChallenge | None:
    deadline = time.monotonic() + NOCAPTCHA_PROBE_WAIT_SECONDS
    probe: dict[str, Any] = {}
    while time.monotonic() < deadline:
        check_active_cancel()
        probe = _probe_page(page)
        if str(probe.get("sitekey") or "").strip():
            break
        sleep_active_cancel(0.25)

    sitekey = str(probe.get("sitekey") or "").strip()
    if not sitekey:
        try:
            sitekey = _sitekey_from_html(str(getattr(page, "html", "") or ""))
        except Exception:
            sitekey = ""
    if not sitekey:
        return None

    size = str(probe.get("size") or "").strip().lower()
    if size not in {"normal", "invisible"}:
        size = "normal"
    action = str(probe.get("action") or "").strip()
    referer = _page_url(page) or str(probe.get("href") or "").strip()
    if not referer:
        return None
    title = str(probe.get("title") or "").strip()
    if not title:
        try:
            title = str(getattr(page, "title", "") or "").strip()
        except Exception:
            title = ""
    return RecaptchaChallenge(
        sitekey=sitekey,
        size=size,
        enterprise=bool(probe.get("enterprise")),
        action=action,
        title=title or "Google Accounts",
        referer=referer,
        user_agent=str(probe.get("user_agent") or "").strip(),
        hl=str(probe.get("hl") or "").strip(),
        sa=str(probe.get("sa") or "").strip(),
        s=str(probe.get("s") or "").strip(),
    )


def _build_token_payload(challenge: RecaptchaChallenge) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "sitekey": challenge.sitekey,
        "referer": challenge.referer,
        "size": challenge.size,
        "title": challenge.title,
        "internal": False,
        "timeout": int(NOCAPTCHA_SOLVE_TIMEOUT_SECONDS),
    }
    if challenge.size == "invisible" and challenge.action:
        payload["action"] = challenge.action
    if challenge.hl:
        payload["hl"] = challenge.hl
    if challenge.sa:
        # Google Accounts Enterprise 的 anchor 会带 sa=signin。
        payload["sa"] = challenge.sa
    if challenge.s:
        # Enterprise anchor 带会话绑定值 s（Google Accounts、Steam 等），
        # 打码时必须原样带上，否则 Google 校验会判定 token 无效。
        payload["s"] = challenge.s
    if challenge.user_agent:
        # 让服务端生成与当前真实浏览器一致的 token 指纹；这不是 UI 展示字段。
        payload["user_agent"] = challenge.user_agent
    return payload


def _safe_diagnostic_text(value: Any, limit: int = 160) -> str:
    """把上游诊断字段压成单行短文本；不记录请求头、token 或其余响应内容。"""
    raw = "" if value is None else str(value)
    text = " ".join(raw.split())
    return text[:limit]


def _log_failed_response(data: dict[str, Any]) -> None:
    logger.warning(
        "[nocaptcha] 调用失败: status=%s msg=%s id=%s",
        _safe_diagnostic_text(data.get("status"), 32),
        _safe_diagnostic_text(data.get("msg")),
        _safe_diagnostic_text(data.get("id"), 96),
    )


def _parse_token_response(data: Any) -> NoCaptchaToken:
    if not isinstance(data, dict):
        raise ValueError("noCaptcha 返回格式无效")
    if str(data.get("status")) != "1":
        _log_failed_response(data)
        message = str(data.get("msg") or "noCaptcha 调用失败").strip()
        normalized = message.casefold()
        if any(
            marker in normalized
            for marker in (
                "系统繁忙",
                "服务繁忙",
                "请求频繁",
                "稍后重试",
                "超时",
                "timeout",
                "timed out",
                "busy",
                "rate limit",
                "请求出错",
            )
        ):
            raise _NoCaptchaTransientError(message[:160])
        raise ValueError(message[:160])
    body = data.get("data")
    if not isinstance(body, dict):
        raise ValueError("noCaptcha 响应缺少 data")
    token = str(body.get("token") or "").strip()
    if not token:
        raise ValueError("noCaptcha 响应缺少 token")
    return NoCaptchaToken(
        token=token,
        request_id=str(data.get("id") or ""),
        cost=str(data.get("cost") or ""),
        user_agent=str(body.get("user_agent") or ""),
        sec_ch_ua=str(body.get("sec_ch_ua") or ""),
    )


def _request_token(
    challenge: RecaptchaChallenge,
    api_key: str,
    *,
    cancel_token=None,
) -> NoCaptchaToken:
    check_active_cancel(cancel_token)
    url = NOCAPTCHA_ENTERPRISE_URL if challenge.enterprise else NOCAPTCHA_UNIVERSAL_URL
    headers = {
        "User-Token": api_key,
        "Content-Type": "application/json",
    }
    payload = _build_token_payload(challenge)
    client = httpx.Client(timeout=httpx.Timeout(NOCAPTCHA_HTTP_TIMEOUT_SECONDS, connect=10.0))
    unregister = register_httpx_client_cancel(client, cancel_token)
    try:
        response = client.post(url, headers=headers, json=payload)
    finally:
        unregister()
        client.close()
    if response.status_code in {408, 425, 429} or 500 <= response.status_code < 600:
        raise _NoCaptchaTransientError(
            f"noCaptcha 服务暂时不可用（HTTP {response.status_code}）"
        )
    if not 200 <= response.status_code < 300:
        raise ValueError(f"noCaptcha 请求被拒绝（HTTP {response.status_code}）")
    try:
        data = response.json()
    except Exception as exc:
        raise ValueError(f"noCaptcha 返回非 JSON（HTTP {response.status_code}）") from exc
    return _parse_token_response(data)


@contextmanager
def _no_captcha_request_slot(cancel_token=None):
    """限制全局同时发出的 noCaptcha 请求数，等待期间可立即响应取消。"""
    while not _nocaptcha_request_semaphore.acquire(timeout=0.1):
        check_active_cancel(cancel_token)
    try:
        check_active_cancel(cancel_token)
        yield
    finally:
        _nocaptcha_request_semaphore.release()


def _is_retryable_request_error(exc: Exception) -> bool:
    return isinstance(exc, (_NoCaptchaTransientError, httpx.TransportError))


def _request_token_with_retry(
    challenge: RecaptchaChallenge,
    api_key: str,
    *,
    on_step: StepCallback | None = None,
    cancel_token=None,
) -> NoCaptchaToken:
    attempts = max(1, int(NOCAPTCHA_REQUEST_ATTEMPTS))
    for attempt in range(1, attempts + 1):
        check_active_cancel(cancel_token)
        try:
            with _no_captcha_request_slot(cancel_token):
                return _request_token(
                    challenge,
                    api_key,
                    cancel_token=cancel_token,
                )
        except CancelledError:
            raise
        except Exception as exc:
            if attempt >= attempts or not _is_retryable_request_error(exc):
                raise
            retry_delay = NOCAPTCHA_RETRY_DELAY_SECONDS * (2 ** (attempt - 1))
            reason = (
                "请求超时"
                if isinstance(exc, httpx.TimeoutException)
                else "网络或服务临时异常"
            )
            message = f"noCaptcha {reason}，正在重试（{attempt + 1}/{attempts}）"
            logger.warning(
                "[nocaptcha] 第 %s/%s 次请求失败（%s），%.2f 秒后重试",
                attempt,
                attempts,
                exc,
                retry_delay,
            )
            _emit_step(on_step, "人机验证打码", "info", message)
            sleep_active_cancel(retry_delay, cancel_token)
    raise AssertionError("noCaptcha 重试循环未返回结果")


def _inject_token(page, challenge: RecaptchaChallenge, token: str) -> dict[str, Any]:
    script = (
        _INJECT_TOKEN_JS.replace("__TOKEN__", json.dumps(token))
        .replace("__SITEKEY__", json.dumps(challenge.sitekey))
    )
    try:
        raw = page.run_js(script)
    except CancelledError:
        raise
    except Exception as exc:
        # 回调触发页面跳转时，执行上下文可能恰好销毁；后续由页面是否离开
        # reCAPTCHA 来判断是否已提交，不把上下文丢失直接当成注入失败。
        logger.debug("[nocaptcha] 回填 token 时页面发生切换: %s", exc)
        return {"context_lost": True}
    return raw if isinstance(raw, dict) else {}


def _click_challenge_continue(page) -> str:
    try:
        label = page.run_js(_CLICK_CHALLENGE_JS)
    except CancelledError:
        raise
    except Exception:
        return ""
    return str(label or "").strip()


def _url_path_identity(url: str) -> tuple[str, str]:
    try:
        parsed = urlsplit(str(url or "").strip())
    except Exception:
        return "", ""
    host = str(parsed.hostname or "").casefold()
    path = str(parsed.path or "").rstrip("/").casefold()
    return host, path


def _is_recaptcha_challenge_path(path: str) -> bool:
    return "/challenge/recaptcha" in path or "/challenge/captcha" in path


def _is_still_on_challenge(
    page, original_url: str, original_sitekey: str
) -> bool | None:
    """判断是否仍在验证页；``None`` 表示页面探测暂时失败、状态未知。"""
    current_url = _page_url(page)
    original_host, original_path = _url_path_identity(original_url)
    current_host, current_path = _url_path_identity(current_url)

    # challenge 路径相同即仍在当前验证页，TL 等查询参数刷新不能视为通过。
    if current_path and _is_recaptcha_challenge_path(current_path):
        return True

    probe = _probe_page(page)
    if not probe:
        return None
    current_key = str(probe.get("sitekey") or "").strip()
    if probe.get("present") or current_key:
        return True
    if current_url and original_url and (current_host, current_path) != (
        original_host,
        original_path,
    ):
        return False
    return False


def _wait_for_challenge_transition(
    page,
    *,
    original_url: str,
    challenge: RecaptchaChallenge,
    callbacks_invoked: int,
    cancel_token=None,
) -> bool:
    started = time.monotonic()
    clicked = False
    deadline = started + NOCAPTCHA_SOLVE_WAIT_SECONDS
    leave_since: float | None = None
    while time.monotonic() < deadline:
        check_active_cancel(cancel_token)
        now = time.monotonic()
        challenge_state = _is_still_on_challenge(
            page, original_url, challenge.sitekey
        )
        if challenge_state is False:
            if leave_since is None:
                leave_since = now
            elif now - leave_since >= NOCAPTCHA_STABLE_LEAVE_SECONDS:
                return True
        else:
            # 明确仍在验证页或探测暂时失败，都重新开始连续离页计时。
            leave_since = None

        # 有回调时先给页面 1.4 秒自行跳转；没有回调则直接尝试主按钮。
        click_due = started + (1.4 if callbacks_invoked else 0.8)
        # 只在明确仍处于 reCAPTCHA 时点击，避免页面已经切到密码页后误点提交。
        if not clicked and challenge_state is True and now >= click_due:
            clicked = True
            _click_challenge_continue(page)
        sleep_active_cancel(0.35, cancel_token)
    return False


def _solve_detected_challenge(
    page,
    challenge: RecaptchaChallenge,
    api_key: str,
    widget_key: tuple[str, str, str, str, str],
    *,
    on_step: StepCallback | None = None,
    cancel_token=None,
) -> bool:
    try:
        token = _request_token_with_retry(
            challenge,
            api_key,
            on_step=on_step,
            cancel_token=cancel_token,
        )
    except CancelledError:
        raise
    except Exception as exc:
        message = f"noCaptcha 打码失败（{exc}），已回退人工接管"
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    check_active_cancel(cancel_token)
    injected = _inject_token(page, challenge, token.token)
    _emit_step(on_step, "人机验证打码", "info", "noCaptcha 已返回 token，正在回填并提交")
    callbacks = int(injected.get("callbacks") or 0)
    areas = int(injected.get("textareas") or 0)
    if not injected.get("context_lost") and areas <= 0 and callbacks <= 0:
        message = "noCaptcha token 回填失败（页面无响应框且未找到回调），已回退人工接管"
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    solved = _wait_for_challenge_transition(
        page,
        original_url=challenge.referer,
        challenge=challenge,
        callbacks_invoked=callbacks,
        cancel_token=cancel_token,
    )
    if not solved:
        # Google 已实际拒绝这个挑战会话。继续往同一 widget 注入新 token 只会
        # 反复触发错误态；刷新页面拿到新的 ``s`` 后会自动解除隔离。
        _mark_widget_rejected(widget_key)
        message = (
            "noCaptcha token 未能通过 Google 校验，当前验证组件的会话已失效，"
            "已停止重复打码并回退人工接管"
        )
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    _clear_rejected_widget(widget_key)
    cost = f"，耗时 {token.cost}" if token.cost else ""
    request_id = f"，id={token.request_id}" if token.request_id else ""
    logger.info("[nocaptcha] 打码完成%s%s", cost, request_id)
    _emit_step(on_step, "人机验证打码", "ok", "noCaptcha 已通过人机验证，继续自动化流程")
    return True


def _wait_for_solve_flight(flight: _SolveFlight, cancel_token=None) -> bool:
    while not flight.done.wait(timeout=0.2):
        check_active_cancel(cancel_token)
    return flight.result


def solve_recaptcha_if_enabled(
    page,
    *,
    task_label: str = "当前操作",
    on_step: StepCallback | None = None,
    cancel_token=None,
) -> bool:
    """检测并自动完成当前页面的 Google reCAPTCHA。

    关闭、未配置 Token、识别失败、noCaptcha 失败或 Google 拒绝 token 时均返回
    ``False``，让其调用方保留原有人工接管路径。成功表示 Google 已离开当前验证
    页；调用方仍应继续原状态机确认最终结果。
    """
    enabled = runtime_config.get_bool("nocaptcha_enabled")
    api_key = runtime_config.get_str("nocaptcha_api_key").strip()
    if not enabled:
        return False
    if not api_key:
        message = f"{task_label}触发人机验证，但 noCaptcha User-Token 未配置，已回退人工接管"
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    check_active_cancel(cancel_token)
    challenge = _detect_challenge(page)
    if challenge is None:
        message = f"{task_label}触发人机验证，但未从页面识别到 reCAPTCHA sitekey，已回退人工接管"
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    widget_key = _widget_key(page, challenge)
    with _solve_flight_lock:
        now = time.monotonic()
        _prune_rejected_widgets(now)
        flight = _solve_flights.get(widget_key)
        is_owner = flight is None
        if is_owner:
            if widget_key in _rejected_widgets:
                rejected = True
            else:
                rejected = False
                flight = _SolveFlight()
                _solve_flights[widget_key] = flight
        else:
            rejected = False

    if rejected:
        message = (
            f"{task_label}当前 reCAPTCHA 会话已被 Google 判为无效，"
            "不再重复消耗打码额度，已回退人工接管"
        )
        _emit_step(on_step, "人机验证打码", "fail", message)
        logger.warning("[nocaptcha] %s", message)
        return False

    if not is_owner:
        logger.info("[nocaptcha] 同一页面正在打码，复用进行中的结果")
        return _wait_for_solve_flight(flight, cancel_token)

    action_text = f"，action={challenge.action}" if challenge.action else ""
    logger.info(
        "[nocaptcha] 开始打码: enterprise=%s size=%s%s",
        challenge.enterprise,
        challenge.size,
        action_text,
    )
    _emit_step(on_step, "人机验证打码", "info", "已检测到 Google reCAPTCHA，正在调用 noCaptcha")

    try:
        flight.result = _solve_detected_challenge(
            page,
            challenge,
            api_key,
            widget_key,
            on_step=on_step,
            cancel_token=cancel_token,
        )
        return flight.result
    finally:
        with _solve_flight_lock:
            if _solve_flights.get(widget_key) is flight:
                _solve_flights.pop(widget_key, None)
        flight.done.set()


__all__ = [
    "NOCAPTCHA_ENTERPRISE_URL",
    "NOCAPTCHA_UNIVERSAL_URL",
    "NoCaptchaToken",
    "RecaptchaChallenge",
    "is_recaptcha_solver_enabled",
    "solve_recaptcha_if_enabled",
]
