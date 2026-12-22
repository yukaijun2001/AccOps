"""Google Payments 国家/地区切换编排。

定位与重验证由浏览器完成；真正提交关闭旧 profile / 保存美国账单资料的
请求由 :mod:`services.payments_api` 通过 httpx 重放，最后以 Settings 页面
可见的 Country/Region 作为成功判定依据。
"""
from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from core.parsing import with_google_hl
from services.auth_steps import enter_password, enter_totp
from services.automation.types import AutomationResult, StepTracker
from services.page_wait import safe_navigate, safe_url
from services.payment_profile import record_payment_profile_result
from services.payments_api import (
    PAYMENTS_BASE_URL,
    PAYMENTS_SETTINGS_PATH,
    SAVE_INSTRUMENT_URL_PATTERN,
    WIPEOUT_SUBMIT_URL_PATTERN,
    CapturedRequest,
    PaymentsAPI,
    PaymentsPageStateError,
    PaymentsProtocolError,
    PaymentsSettingsSnapshot,
    SaveInstrumentResult,
    build_close_payload,
    build_wipeout_submit_url,
    cookie_jar_from_records,
    extract_authuser,
    parse_payments_frame_state,
    parse_save_response,
    parse_settings_text,
)
from services.region import REGION_SOURCE_VERIFIED, record_account_region

logger = logging.getLogger(__name__)

_US_STATE_NAMES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho",
    "IL": "Illinois", "IN": "Indiana", "IA": "Iowa", "KS": "Kansas",
    "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
    "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi",
    "MO": "Missouri", "MT": "Montana", "NE": "Nebraska", "NV": "Nevada",
    "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
    "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma",
    "OR": "Oregon", "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia",
    "WI": "Wisconsin", "WY": "Wyoming", "DC": "District of Columbia",
}
_US_STATE_CODES = {name.casefold(): code for code, name in _US_STATE_NAMES.items()}

_SETTINGS_CONTENT_MARKERS = (
    "country/region",
    "payments profile id",
    "add a payment method",
    "no payments profile",
    "quốc gia/khu vực",
    "id hồ sơ thanh toán",
    "quốc gia/vùng",
    "mã hồ sơ thanh toán",
    "hồ sơ thanh toán",
    "国家/地区",
    "國家/地區",
    "付款资料 id",
    "付款資料 id",
    "国/地域",
    "支払いプロフィール id",
    "국가/지역",
    "결제 프로필 id",
    "pays/région",
    "id du profil de paiement",
    "país/región",
    "id de perfil de pagos",
    "país/região",
    "id do perfil de pagamentos",
    "land/region",
    "zahlungsprofil-id",
    "страна/регион",
    "id платежного профиля",
    "ülke/bölge",
    "ödeme profili kimliği",
    "negara/wilayah",
    "id profil pembayaran",
)
_SETTINGS_VERIFY_MARKER = "verify to see payments info"
_SETTINGS_VERIFY_MARKERS = (
    _SETTINGS_VERIFY_MARKER,
    "verify your identity",
    "验证以查看付款信息",
    "验证您的身份",
    "驗證以查看付款資訊",
    "xác minh để xem thông tin thanh toán",
    "xác minh danh tính",
    "支払い情報を表示するには認証",
    "本人確認",
    "결제 정보를 보려면 인증",
    "본인 확인",
    "verifica para ver la información de pagos",
    "vérifiez pour voir les informations de paiement",
    "verifizieren, um zahlungsinformationen",
    "verifique para ver informações de pagamento",
    "подтвердите, чтобы просмотреть платежную информацию",
    "تحقق لعرض معلومات الدفع",
    "ตรวจสอบเพื่อดูข้อมูลการชำระเงิน",
    "verifikasi untuk melihat info pembayaran",
)
_SIGNED_OUT_MARKERS = (
    "signed out",
    "已退出",
    "已登出",
    "đã đăng xuất",
    "ログアウト済み",
    "로그아웃됨",
    "déconnecté",
    "abgemeldet",
    "sesión cerrada",
    "desconectado",
    "desconectada",
    "disconnesso",
    "disconnessa",
    "saiu",
    "sair da conta",
    "ออกจากระบบแล้ว",
    "telah keluar",
    "oturumu kapatıldı",
    "تم تسجيل الخروج",
    "вышел из аккаунта",
)
_AUTH_CONTINUE_TEXT_MARKERS = (
    "verify it",
    "verify your",
    "verify to see",
    "确认是您",
    "验证",
    "xác minh",
    "本人確認",
    "본인 확인",
    "verifica",
    "vérifiez",
    "vérifier",
    "verifizieren",
    "verifique",
    "подтвердить",
    "подтвердите",
    "تحقق",
    "ยืนยัน",
    "verifikasi",
    "konfirmasi",
)
_SIGNUP_CTA_CLASS_TOKENS = (
    "button.VfPpkd-LgbsSe-OWXEXe-k8QpJ",
    "button.VfPpkd-LgbsSe",
)

_WIPEOUT_BLOCKED_MARKERS = (
    "before your payments profile can be closed",
    "resolve the following issues",
    "active subscriptions or services",
    "you have active subscriptions",
    "need to close them first",
    "请先解决以下问题",
    "有效订阅",
    "有效的订阅或服务",
    "先关闭这些订阅",
    "請先解決以下問題",
    "有效訂閱",
    "有効な定期購入",
    "以下の問題を解決してください",
    "활성 구독 또는 서비스",
    "gói đăng ký hoặc dịch vụ đang hoạt động",
    "abonnements ou services actifs",
    "suscripciones o servicios activos",
    "aktive abos oder dienste",
    "assinaturas ou serviços ativos",
    "активные подписки или сервисы",
)
_NON_ADS_KNOWN_SERVICES = (
    "Google Cloud",
    "Google Workspace",
    "Google Play",
    "Google One",
    "YouTube",
    "Google Fi",
    "Google Store",
    "Google Domains",
    "AdSense",
    "AdMob",
    "Google Merchant Center",
)
_ADS_SETTINGS_URL = "https://ads.google.com/aw/settings/account"
_ADS_CANCELED_STATUS_MARKERS = (
    "is canceled",
    "is cancelled",
    "account: canceled",
    "account: cancelled",
    "account canceled",
    "account cancelled",
    "account is canceled",
    "account is cancelled",
    "status: canceled",
    "status: cancelled",
    "已撤销",
    "已撤銷",
    "已取消",
    "キャンセル済み",
    "キャンセルされています",
    "취소됨",
    "취소되었습니다",
    "đã bị hủy",
    "đã hủy",
    "est annulé",
    "wurde gekündigt",
    "está cancelada",
    "foi cancelada",
    "отменен",
    "отменён",
    "dibatalkan",
    "iptal edildi",
)
_ADS_REACTIVATE_MARKERS = (
    "reactivate",
    "重新激活",
    "重新啟用",
    "重新启用",
    "再有効化",
    "다시 활성화",
    "kích hoạt lại",
    "réactiver",
    "reaktivieren",
    "reactivar",
    "восстановить",
    "riattiva",
)
_ADS_CANCEL_TRIGGER_TEXTS = (
    "cancel my account",
    "cancel account",
    "撤销我的账号",
    "撤销账号",
    "撤銷我的帳戶",
    "取消我的帳戶",
    "取消我的账号",
    "アカウントをキャンセル",
    "내 계정 취소",
    "hủy tài khoản của tôi",
    "annuler mon compte",
    "mein konto kündigen",
    "cancelar mi cuenta",
    "cancelar minha conta",
    "отменить мой аккаунт",
    "batalkan akun saya",
    "hesabımı iptal et",
)
_ADS_CONFIRM_CANCEL_TEXTS = (
    "cancel account",
    "cancel my account",
    "撤销账号",
    "撤銷帳戶",
    "取消帳戶",
    "取消账号",
    "アカウントをキャンセル",
    "계정 취소",
    "hủy tài khoản",
    "annuler le compte",
    "konto kündigen",
    "cancelar cuenta",
    "cancelar conta",
    "отменить аккаунт",
    "batalkan akun",
    "hesabı iptal et",
)
_CLOSE_PROFILE_LINK_TIMEOUT = 12.0

_XHR_CAPTURE_HOOK = r"""
return (function(pattern) {
  var state = window.__accopsPaymentsCaptureState;
  if (!state) {
    state = {
      patched: false,
      pattern: '',
      block: true,
      capture: null,
      seen: []
    };
    window.__accopsPaymentsCaptureState = state;
  }
  state.pattern = pattern;
  state.block = true;
  state.capture = null;
  state.seen = [];

  function stringifyBody(body) {
    if (body == null) return '';
    if (typeof body === 'string') return body;
    try {
      if (typeof URLSearchParams !== 'undefined' && body instanceof URLSearchParams) {
        return body.toString();
      }
    } catch (_) {}
    try {
      return String(body);
    } catch (_) {
      return '';
    }
  }

  function recordSeen(kind, method, url) {
    if (!state.seen) state.seen = [];
    if (state.seen.length >= 20) state.seen.shift();
    state.seen.push({kind: kind, method: String(method || 'GET').toUpperCase(), url: String(url || '')});
  }

  function normalizeHeaders(rawHeaders) {
    var out = {};
    if (!rawHeaders) return out;
    try {
      if (typeof Headers !== 'undefined' && rawHeaders instanceof Headers) {
        rawHeaders.forEach(function(value, key) { out[String(key)] = String(value); });
        return out;
      }
    } catch (_) {}
    if (Array.isArray(rawHeaders)) {
      for (var i = 0; i < rawHeaders.length; i++) {
        if (rawHeaders[i] && rawHeaders[i].length >= 2) {
          out[String(rawHeaders[i][0])] = String(rawHeaders[i][1]);
        }
      }
      return out;
    }
    Object.keys(rawHeaders).forEach(function(key) {
      out[String(key)] = String(rawHeaders[key]);
    });
    return out;
  }

  if (!state.patched) {
    var originalOpen = XMLHttpRequest.prototype.open;
    var originalSetHeader = XMLHttpRequest.prototype.setRequestHeader;
    var originalSend = XMLHttpRequest.prototype.send;
    XMLHttpRequest.prototype.open = function(method, url) {
      this.__accopsMethod = method;
      this.__accopsUrl = new URL(String(url), window.location.href).href;
      this.__accopsHeaders = {};
      return originalOpen.apply(this, arguments);
    };
    XMLHttpRequest.prototype.setRequestHeader = function(name, value) {
      this.__accopsHeaders = this.__accopsHeaders || {};
      this.__accopsHeaders[String(name)] = String(value);
      return originalSetHeader.apply(this, arguments);
    };
    XMLHttpRequest.prototype.send = function(body) {
      recordSeen('xhr', this.__accopsMethod || 'GET', this.__accopsUrl || '');
      if (state.pattern && this.__accopsUrl && this.__accopsUrl.indexOf(state.pattern) !== -1) {
        state.capture = {
          url: this.__accopsUrl,
          method: this.__accopsMethod || 'POST',
          body: stringifyBody(body),
          headers: this.__accopsHeaders || {}
        };
        if (state.block) {
          return;
        }
      }
      return originalSend.apply(this, arguments);
    };

    if (typeof window.fetch === 'function') {
      var originalFetch = window.fetch;
      window.fetch = function(input, init) {
        var rawUrl = typeof input === 'string' ? input : (input && input.url) || '';
        var resolvedUrl = rawUrl ? new URL(String(rawUrl), window.location.href).href : '';
        var method = (init && init.method) || (input && input.method) || 'GET';
        recordSeen('fetch', method, resolvedUrl);
        if (state.pattern && resolvedUrl && resolvedUrl.indexOf(state.pattern) !== -1) {
          state.capture = {
            url: resolvedUrl,
            method: String(method).toUpperCase(),
            body: stringifyBody(init && init.body),
            headers: normalizeHeaders(init && init.headers)
          };
          if (state.block) {
            return new Promise(function() {});
          }
        }
        return originalFetch.apply(this, arguments);
      };
    }
    state.patched = true;
  }
  return true;
})(__ACC_OPS_PATTERN__)
"""


def _visible_text(surface) -> str:
    try:
        return str(surface.run_js("return document.body ? document.body.innerText : ''") or "")
    except Exception:
        return ""


def _surfaces(page) -> list[Any]:
    """返回当前浏览器 tab 及 iframe，供重验证弹窗扫描。"""
    rows: list[Any] = []
    seen: set[int] = set()

    def add(obj) -> None:
        ident = id(obj)
        if ident not in seen:
            seen.add(ident)
            rows.append(obj)

    add(page)
    try:
        tabs = page.get_tabs()
    except Exception:
        tabs = []
    for tab in tabs:
        add(tab)
        try:
            for frame in tab.get_frames(timeout=0.5):
                add(frame)
        except Exception:
            continue
    try:
        for frame in page.get_frames(timeout=0.5):
            add(frame)
    except Exception:
        pass
    return rows


def _find_frame(page, url_pattern: str, *, timeout: float = 25.0, cancel_token=None):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return None
        for surface in _surfaces(page):
            try:
                if url_pattern in safe_url(surface):
                    return surface
            except Exception:
                continue
        time.sleep(0.5)
    return None


def _settings_frames(page) -> list[Any]:
    """返回当前页面/标签下全部 embedded_settings iframe。"""
    rows: list[Any] = []
    for surface in _surfaces(page):
        try:
            parsed = urlsplit(safe_url(surface).casefold())
            if "payments.google.com" in parsed.netloc and "embedded_settings" in parsed.path:
                rows.append(surface)
        except Exception:
            continue
    return rows


def _has_expired_settings_iframe_session(page) -> bool:
    """检测 embedded_settings iframe 被 passive ServiceLogin 返回 401（会话失效）。"""
    for surface in _surfaces(page):
        try:
            parsed = urlsplit(safe_url(surface).casefold())
        except Exception:
            continue
        if (
            "accounts.google.com" in parsed.netloc
            and "servicelogin" in parsed.path
            and "embedded_settings" in parsed.query
        ):
            text = _visible_text(surface).casefold()
            if any(
                marker in text
                for marker in ("401.", "malformed", "that’s an error", "that's an error")
            ):
                return True
    return False


def _is_settings_content(text: str) -> bool:
    folded = (text or "").casefold()
    return any(marker in folded for marker in _SETTINGS_CONTENT_MARKERS)


def _extract_settings_dom_snapshot(frame) -> PaymentsSettingsSnapshot | None:
    """通过语言无关的 DOM 结构提取 Payments Settings profile 信息。"""
    if not hasattr(frame, "run_js"):
        return None
    try:
        raw = frame.run_js(
            r"""
            return (function() {
              var countryInput = document.querySelector('input[name="COUNTRY"]');
              var countryCode = (countryInput && countryInput.value ? countryInput.value : '').trim().toUpperCase();
              var display = document.querySelector('.countryselector-display-container, .b3id-country-selector');
              var countryName = '';
              if (display) {
                if (!countryCode) {
                  countryCode = (display.getAttribute('data-value') || '').trim().toUpperCase();
                }
                countryName = (
                  display.getAttribute('data-initial-display-name') ||
                  display.textContent ||
                  ''
                ).replace(/\s+/g, ' ').trim();
              }
              if (!countryCode && countryName) {
                var cm = countryName.match(/\(([A-Z]{2})\)/);
                if (cm) countryCode = cm[1];
              }
              if (countryName) {
                countryName = countryName.replace(/\s*\([A-Z]{2}\)\s*$/, '').trim();
              }
              var idNode = document.querySelector('[data-name="customerNumber"]');
              var profileId = '';
              if (idNode) {
                var im = (idNode.textContent || '').match(/\b\d{4}-\d{4}-\d{4}\b/);
                if (im) profileId = im[0];
              }
              if (!profileId && countryCode) {
                var bodyText = document.body ? (document.body.innerText || '') : '';
                var bm = bodyText.match(/\b\d{4}-\d{4}-\d{4}\b/);
                if (bm) profileId = bm[0];
              }
              if (!countryCode && !profileId) return null;
              return {
                country_code: countryCode,
                country_name: countryName,
                profile_id: profileId
              };
            })()
            """
        )
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    country_code = str(raw.get("country_code") or "").strip().upper()
    if country_code and not re.fullmatch(r"[A-Z]{2}", country_code):
        country_code = ""
    country_name = str(raw.get("country_name") or "").strip()
    profile_id = str(raw.get("profile_id") or "").strip()
    if not (country_code or profile_id):
        return None
    return PaymentsSettingsSnapshot(
        country_code=country_code,
        country_name=country_name,
        profile_id=profile_id,
    )


def _has_visible_signup_cta(surface) -> bool:
    """检测 /gp/w/home/signup 页面是否存在可见的主按钮（语言无关）。"""
    if not hasattr(surface, "run_js"):
        return False
    tokens_json = json.dumps(list(_SIGNUP_CTA_CLASS_TOKENS))
    js = r"""
    return (function(classTokens) {
      function normalizeSelector(token) {
        var t = String(token || '').trim();
        if (!t) return '';
        if (t.charAt(0) === '.' || t.indexOf(' ') !== -1 || t.indexOf('[') !== -1 || t.indexOf('.') !== -1) {
          return t;
        }
        return '.' + t;
      }
      var selectors = [];
      for (var i = 0; i < classTokens.length; i++) {
        var s = normalizeSelector(classTokens[i]);
        if (s) selectors.push(s);
      }
      selectors.push('main button', '[role="main"] button', 'main [role="button"]', 'c-wiz button');
      for (var j = 0; j < selectors.length; j++) {
        var nodes = [];
        try {
          nodes = document.querySelectorAll(selectors[j]);
        } catch (_) {
          continue;
        }
        for (var k = 0; k < nodes.length; k++) {
          var el = nodes[k];
          if (el.closest && el.closest('header, nav, [role="banner"], [role="navigation"]')) continue;
          if (!el.getClientRects || !el.getClientRects().length) continue;
          var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
          if (!r || r.width < 60 || r.height < 24) continue;
          var cs = window.getComputedStyle ? getComputedStyle(el) : null;
          if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
          if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
          if ((el.textContent || '').replace(/\s+/g, ' ').trim()) {
            return true;
          }
        }
      }
      return false;
    })(__CLASS_TOKENS__)
    """.replace("__CLASS_TOKENS__", tokens_json)
    try:
        return surface.run_js(js) is True
    except Exception:
        return False


def _click_signup_primary_cta(page) -> bool:
    """在 /gp/w/home/signup 页面按结构点击主 CTA 按钮（兼容非英文文案）。"""
    tokens_json = json.dumps(list(_SIGNUP_CTA_CLASS_TOKENS))
    surfaces = _surfaces(page)
    # 优先尝试 URL 包含 /signup 的 surface，再回退到其余非 accounts/embedded_settings surface
    ordered = sorted(
        surfaces,
        key=lambda s: 0 if "/signup" in safe_url(s).casefold() else 1,
    )
    for surface in ordered:
        if not hasattr(surface, "run_js"):
            continue
        url = safe_url(surface).casefold()
        if "accounts.google.com" in url or "embedded_settings" in url:
            continue
        use_real_click = hasattr(surface, "ele")
        js = r"""
        return (function(classTokens, markOnly) {
          var prev = document.querySelectorAll('[data-accops-signup-cta="1"]');
          for (var p = 0; p < prev.length; p++) prev[p].removeAttribute('data-accops-signup-cta');
          function normalizeSelector(token) {
            var t = String(token || '').trim();
            if (!t) return '';
            if (t.charAt(0) === '.' || t.indexOf(' ') !== -1 || t.indexOf('[') !== -1 || t.indexOf('.') !== -1) {
              return t;
            }
            return '.' + t;
          }
          var selectors = [];
          for (var i = 0; i < classTokens.length; i++) {
            var s = normalizeSelector(classTokens[i]);
            if (s) selectors.push(s);
          }
          selectors.push('main button', '[role="main"] button', 'main [role="button"]', 'c-wiz button');
          for (var j = 0; j < selectors.length; j++) {
            var nodes = [];
            try {
              nodes = document.querySelectorAll(selectors[j]);
            } catch (_) {
              continue;
            }
            for (var k = 0; k < nodes.length; k++) {
              var el = nodes[k];
              if (el.closest && el.closest('header, nav, [role="banner"], [role="navigation"]')) continue;
              if (!el.getClientRects || !el.getClientRects().length) continue;
              var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
              if (!r || r.width < 60 || r.height < 24) continue;
              var cs = window.getComputedStyle ? getComputedStyle(el) : null;
              if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
              if (el.disabled || el.getAttribute('aria-disabled') === 'true') continue;
              if (!(el.textContent || '').replace(/\s+/g, ' ').trim()) continue;
              el.scrollIntoView && el.scrollIntoView({block: 'center', inline: 'nearest'});
              if (markOnly) {
                el.setAttribute('data-accops-signup-cta', '1');
                return true;
              }
              el.focus && el.focus();
              el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
              el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
              el.click();
              return true;
            }
          }
          return false;
        })(__CLASS_TOKENS__, __MARK_ONLY__)
        """.replace("__CLASS_TOKENS__", tokens_json).replace(
            "__MARK_ONLY__", "true" if use_real_click else "false"
        )
        try:
            matched = surface.run_js(js) is True
        except Exception:
            continue
        if not matched:
            continue
        if not use_real_click:
            return True
        try:
            btn = surface.ele('css:[data-accops-signup-cta="1"]', timeout=1.5)
        except Exception:
            btn = None
        if btn:
            try:
                btn.click()
                return True
            except Exception:
                pass
        try:
            if surface.run_js(
                """
                return (function() {
                  var el = document.querySelector('[data-accops-signup-cta="1"]');
                  if (!el) return false;
                  el.scrollIntoView && el.scrollIntoView({block: 'center', inline: 'nearest'});
                  el.focus && el.focus();
                  el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                  el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                  el.click();
                  return true;
                })()
                """
            ) is True:
                return True
        except Exception:
            continue
    return False


def _is_no_profile_landing(page) -> bool:
    """Settings 路由被重定向到 Add a payment method 时视为尚无 profile。"""
    for surface in _surfaces(page):
        try:
            url = safe_url(surface).casefold()
        except Exception:
            continue
        if "/signup" not in url or "embedded_settings" in url:
            continue
        text = _visible_text(surface).casefold()
        if "add a payment method" in text or "no payments profile" in text:
            return True
        if _has_visible_signup_cta(surface):
            return True
    return False


def _is_settings_wait_interrupted(page) -> bool:
    """页面已跳到重验证、登录页或无资料 signup 页时，立即结束初始空等。"""
    try:
        url = safe_url(page).casefold()
    except Exception:
        url = ""
    if (
        "reauthprompt" in url
        or "accounts.google.com" in url
        or "/signup" in url
        or "p=pay_verify" in url
    ):
        return True
    return _is_payments_reauth_prompt(page) or _is_no_profile_landing(page)


def _find_settings_frame(
    page,
    *,
    timeout: float = 20.0,
    cancel_token=None,
    stop_on_interrupt: bool = False,
):
    """等待并选择真正的 Payments profile Settings iframe。

    Google Payments 包装页通常同时挂载 General settings 与 Payments profile
    两个 ``embedded_settings`` iframe，且前者先出现。不能只按 iframe URL
    命中第一个；必须等待任一 iframe 出现 Country/Region 等账单字段。
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return None
        for frame in _settings_frames(page):
            if (
                _is_settings_content(_visible_text(frame))
                or _extract_settings_dom_snapshot(frame) is not None
            ):
                return frame
        if stop_on_interrupt and _is_settings_wait_interrupted(page):
            return None
        time.sleep(0.5)
    return None


def _click_text(surface, text: str, *, contains: bool = True) -> bool:
    """点击可见的按钮/链接；优先真实鼠标点击以兼容 Google Closure jfk-button。"""
    target = text.casefold()
    use_real_click = hasattr(surface, "ele")
    js = """
    return (function(target, contains, markOnly) {
      var nodes = document.querySelectorAll(
        'button, a, [role="button"], .jfk-button, div[data-button-type="2"]'
      );
      if (markOnly) {
        for (var k = 0; k < nodes.length; k++) {
          nodes[k].removeAttribute('data-accops-click-target');
        }
      }
      for (var i = 0; i < nodes.length; i++) {
        var node = nodes[i];
        if (!node.getClientRects || !node.getClientRects().length) continue;
        var rect = node.getBoundingClientRect ? node.getBoundingClientRect() : {width: 1, height: 1};
        if (rect.width <= 0 || rect.height <= 0) continue;
        var cs = window.getComputedStyle ? getComputedStyle(node) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
        if (
          node.disabled ||
          node.getAttribute('aria-disabled') === 'true' ||
          (node.classList && node.classList.contains('jfk-button-disabled'))
        ) {
          continue;
        }
        var value = (node.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
        if ((contains && value.indexOf(target) !== -1) || (!contains && value === target)) {
          if (node.scrollIntoView) {
            node.scrollIntoView({block: 'center', inline: 'nearest'});
          }
          if (markOnly) {
            node.setAttribute('data-accops-click-target', '1');
            return true;
          }
          node.focus && node.focus();
          node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
          node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
          node.click();
          return true;
        }
      }
      return false;
    })(__ACC_OPS_TARGET__, __ACC_OPS_CONTAINS__, __ACC_OPS_MARK_ONLY__)
    """.replace("__ACC_OPS_TARGET__", json.dumps(target)).replace(
        "__ACC_OPS_CONTAINS__", "true" if contains else "false"
    ).replace("__ACC_OPS_MARK_ONLY__", "true" if use_real_click else "false")
    try:
        matched = bool(surface.run_js(js))
    except Exception:
        return False
    if not matched:
        return False
    if not use_real_click:
        return True

    try:
        ele = surface.ele('css:[data-accops-click-target="1"]', timeout=1.5)
    except Exception:
        ele = None
    if ele:
        try:
            ele.click()
            return True
        except Exception:
            pass

    fallback_js = """
    return (function() {
      var node = document.querySelector('[data-accops-click-target="1"]');
      if (!node) return false;
      node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
      node.focus && node.focus();
      node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
      node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
      node.click();
      return true;
    })()
    """
    try:
        return bool(surface.run_js(fallback_js))
    except Exception:
        return False


def _click_on_any(page, text: str) -> bool:
    return any(_click_text(surface, text) for surface in _surfaces(page))


def _click_selector(surface, selector: str) -> bool:
    """按 CSS 选择器点击首个可见、未禁用的元素（优先真实点击）。"""
    if not hasattr(surface, "run_js"):
        return False
    use_real_click = hasattr(surface, "ele")
    js = r"""
    return (function(selector, markOnly) {
      var prev = document.querySelectorAll('[data-accops-sel-target="1"]');
      for (var p = 0; p < prev.length; p++) prev[p].removeAttribute('data-accops-sel-target');
      var nodes = [];
      try {
        nodes = document.querySelectorAll(selector);
      } catch (_) {
        return false;
      }
      for (var i = 0; i < nodes.length; i++) {
        var node = nodes[i];
        if (!node.getClientRects || !node.getClientRects().length) continue;
        var r = node.getBoundingClientRect ? node.getBoundingClientRect() : {width: 1, height: 1};
        if (r.width <= 0 || r.height <= 0) continue;
        var cs = window.getComputedStyle ? getComputedStyle(node) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
        if (
          node.disabled ||
          node.getAttribute('aria-disabled') === 'true' ||
          (node.classList && (
            node.classList.contains('jfk-button-disabled') ||
            node.classList.contains('b3-button-disabled') ||
            node.classList.contains('is-disabled')
          ))
        ) {
          continue;
        }
        node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
        if (markOnly) {
          node.setAttribute('data-accops-sel-target', '1');
          return true;
        }
        node.focus && node.focus();
        node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
        node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
        node.click();
        return true;
      }
      return false;
    })(__SELECTOR__, __MARK_ONLY__)
    """.replace("__SELECTOR__", json.dumps(selector)).replace(
        "__MARK_ONLY__", "true" if use_real_click else "false"
    )
    try:
        matched = surface.run_js(js) is True
    except Exception:
        return False
    if not matched:
        return False
    if not use_real_click:
        return True
    try:
        ele = surface.ele('css:[data-accops-sel-target="1"]', timeout=1.5)
    except Exception:
        ele = None
    if ele:
        try:
            ele.click()
            return True
        except Exception:
            pass
    try:
        return surface.run_js(
            """
            return (function() {
              var node = document.querySelector('[data-accops-sel-target="1"]');
              if (!node) return false;
              node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
              node.focus && node.focus();
              node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
              node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
              node.click();
              return true;
            })()
            """
        ) is True
    except Exception:
        return False


def _click_text_within(
    surface,
    container_selector: str,
    exact_texts: tuple[str, ...],
    *,
    exclude_selectors: tuple[str, ...] = (),
) -> bool:
    """在限定容器内按精确文案点击可见按钮（支持真实鼠标点击与排除选择器）。"""
    if not hasattr(surface, "run_js") or not exact_texts:
        return False
    targets = [text.strip().casefold() for text in exact_texts if text and text.strip()]
    if not targets:
        return False
    use_real_click = hasattr(surface, "ele")
    js = r"""
    return (function(containerSelector, targets, excludeSelectors, markOnly) {
      var prev = document.querySelectorAll('[data-accops-scoped-target="1"]');
      for (var p = 0; p < prev.length; p++) prev[p].removeAttribute('data-accops-scoped-target');
      function visible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
        return true;
      }
      var containers = [];
      try {
        containers = document.querySelectorAll(containerSelector);
      } catch (_) {
        return false;
      }
      for (var c = 0; c < containers.length; c++) {
        var container = containers[c];
        if (!visible(container)) continue;
        var nodes = container.querySelectorAll('material-button, button, a, [role="button"]');
        for (var i = 0; i < nodes.length; i++) {
          var node = nodes[i];
          if (!visible(node)) continue;
          if (
            node.disabled ||
            node.getAttribute('aria-disabled') === 'true' ||
            (node.classList && node.classList.contains('is-disabled'))
          ) {
            continue;
          }
          var excluded = false;
          for (var e = 0; e < excludeSelectors.length; e++) {
            try {
              if (node.matches && node.matches(excludeSelectors[e])) {
                excluded = true;
                break;
              }
            } catch (_) {}
          }
          if (excluded) continue;
          var value = ((node.innerText || node.textContent) || '').replace(/\s+/g, ' ').trim().toLowerCase();
          if (targets.indexOf(value) === -1) continue;
          node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
          if (markOnly) {
            node.setAttribute('data-accops-scoped-target', '1');
            return true;
          }
          node.focus && node.focus();
          node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
          node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
          node.click();
          return true;
        }
      }
      return false;
    })(__CONTAINER__, __TARGETS__, __EXCLUDES__, __MARK_ONLY__)
    """.replace("__CONTAINER__", json.dumps(container_selector)).replace(
        "__TARGETS__", json.dumps(targets)
    ).replace("__EXCLUDES__", json.dumps(list(exclude_selectors))).replace(
        "__MARK_ONLY__", "true" if use_real_click else "false"
    )
    try:
        matched = surface.run_js(js) is True
    except Exception:
        return False
    if not matched:
        return False
    if not use_real_click:
        return True
    try:
        ele = surface.ele('css:[data-accops-scoped-target="1"]', timeout=1.5)
    except Exception:
        ele = None
    if ele:
        try:
            ele.click()
            return True
        except Exception:
            pass
    try:
        return surface.run_js(
            """
            return (function() {
              var node = document.querySelector('[data-accops-scoped-target="1"]');
              if (!node) return false;
              node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
              node.focus && node.focus();
              node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
              node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
              node.click();
              return true;
            })()
            """
        ) is True
    except Exception:
        return False


def _has_visible_password_input(surface) -> bool:
    if not hasattr(surface, "run_js"):
        return False
    try:
        return surface.run_js(
            """
            return (function() {
              var nodes = document.querySelectorAll('input[type="password"]');
              for (var i = 0; i < nodes.length; i++) {
                var n = nodes[i];
                if (!n.getClientRects || !n.getClientRects().length) continue;
                var r = n.getBoundingClientRect ? n.getBoundingClientRect() : null;
                if (!r || r.width <= 0 || r.height <= 0) continue;
                var cs = window.getComputedStyle ? getComputedStyle(n) : null;
                if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
                return true;
              }
              return false;
            })()
            """
        ) is True
    except Exception:
        return False


def _has_visible_auth_input(surface) -> bool:
    if not hasattr(surface, "run_js"):
        return False
    try:
        url = safe_url(surface).casefold()
    except Exception:
        url = ""
    selector = (
        'input[type="password"], input[type="email"], '
        'input[autocomplete="one-time-code"], '
        '#totpPin, input[name="totpPin"]'
    )
    if "payments.google.com" not in url:
        selector += ', input[type="tel"]'
    try:
        return surface.run_js(
            f"""
            return (function() {{
              var nodes = document.querySelectorAll('{selector}');
              for (var i = 0; i < nodes.length; i++) {{
                var n = nodes[i];
                if (!n.getClientRects || !n.getClientRects().length) continue;
                var r = n.getBoundingClientRect ? n.getBoundingClientRect() : null;
                if (!r || r.width <= 0 || r.height <= 0) continue;
                var cs = window.getComputedStyle ? getComputedStyle(n) : null;
                if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
                return true;
              }}
              return false;
            }})()
            """
        ) is True
    except Exception:
        return False


def _is_payments_reauth_prompt(surface) -> bool:
    """识别 Google Payments 的重验证页面，不依赖单一界面语言。

    优先依据 URL（/reauthprompt）、锁与钥匙插图以及 pay_verify 帮助链接做
    结构判定，再用多语言文案兜底。无论 Google 返回英语、越南语、中文、
    日语、韩语还是其他语言，都会进入同一验证流程。
    """
    try:
        url = safe_url(surface).casefold()
    except Exception:
        url = ""
    if "reauthprompt" in url or "p=pay_verify" in url:
        return True
    if not hasattr(surface, "run_js"):
        return False
    markers = [marker.casefold() for marker in _SETTINGS_VERIFY_MARKERS if marker]
    markers_json = json.dumps(markers)
    js = r"""
    return (function(markers) {
      try {
        if (document.querySelector(
          'img[src*="reauth_lock_illustration"], a[href*="p=pay_verify"], ' +
          '[href*="support.google.com/accounts"][href*="pay_verify"]'
        )) {
          return true;
        }
        var text = ((document.body && document.body.innerText) || '').toLowerCase();
        for (var i = 0; i < markers.length; i++) {
          if (markers[i] && text.indexOf(markers[i]) !== -1) return true;
        }
      } catch (_) {}
      return false;
    })(__MARKERS__)
    """.replace("__MARKERS__", markers_json)
    try:
        return surface.run_js(js) is True
    except Exception:
        return False


def _click_reauth_prompt_cta(surface) -> bool:
    """按结构点击重验证页主按钮，不依赖按钮文案语言。"""
    if not _is_payments_reauth_prompt(surface) or not hasattr(surface, "run_js"):
        return False
    use_real_click = hasattr(surface, "ele")
    js = r"""
    return (function(markOnly) {
      var prev = document.querySelectorAll('[data-accops-auth-cta="1"]');
      for (var p = 0; p < prev.length; p++) prev[p].removeAttribute('data-accops-auth-cta');
      function visible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
        if (!r || r.width < 40 || r.height < 24) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden' || cs.opacity === '0')) {
          return false;
        }
        if (el.disabled || el.getAttribute('aria-disabled') === 'true') return false;
        if (el.classList && (
          el.classList.contains('jfk-button-disabled') ||
          el.classList.contains('b3-button-disabled')
        )) {
          return false;
        }
        return true;
      }
      function pick(selector) {
        var nodes;
        try {
          nodes = document.querySelectorAll(selector);
        } catch (_) {
          return null;
        }
        for (var i = 0; i < nodes.length; i++) {
          var el = nodes[i];
          if (!visible(el)) continue;
          if (el.closest && el.closest(
            'header, nav, footer, [role="banner"], [role="navigation"], [role="contentinfo"]'
          )) {
            continue;
          }
          var text = (el.textContent || '').replace(/\s+/g, ' ').trim();
          if (!text) continue;
          return el;
        }
        return null;
      }
      var selectors = [
        'main button[jsname="LgbsSe"]',
        'main button.nCP5yc',
        'main .jfk-button-action',
        'main [data-button-type="2"]',
        'main button[type="submit"]',
        'main [role="button"][data-button-type="2"]',
        'main [role="button"]',
        'main button',
        'c-wiz button[jsname="LgbsSe"]',
        'c-wiz button.nCP5yc',
        '[data-idom-class*="nCP5yc"]',
        'button[jsname="LgbsSe"]'
      ];
      var target = null;
      for (var s = 0; s < selectors.length && !target; s++) {
        target = pick(selectors[s]);
      }
      if (!target) return false;
      if (target.scrollIntoView) target.scrollIntoView({block: 'center', inline: 'nearest'});
      if (markOnly) {
        target.setAttribute('data-accops-auth-cta', '1');
        return true;
      }
      target.focus && target.focus();
      target.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
      target.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
      target.click();
      return true;
    })(__MARK_ONLY__)
    """.replace("__MARK_ONLY__", "true" if use_real_click else "false")
    try:
        matched = surface.run_js(js) is True
    except Exception:
        return False
    if not matched:
        return False
    if not use_real_click:
        return True
    try:
        ele = surface.ele('css:[data-accops-auth-cta="1"]', timeout=1.5)
    except Exception:
        ele = None
    if ele:
        try:
            ele.click()
            return True
        except Exception:
            pass
    try:
        return surface.run_js(
            """
            return (function() {
              var node = document.querySelector('[data-accops-auth-cta="1"]');
              if (!node) return false;
              node.scrollIntoView && node.scrollIntoView({block: 'center', inline: 'nearest'});
              node.focus && node.focus();
              node.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
              node.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
              node.click();
              return true;
            })()
            """
        ) is True
    except Exception:
        return False


def _click_auth_continue(page) -> bool:
    surfaces = _surfaces(page)
    for surface in surfaces:
        if _click_reauth_prompt_cta(surface):
            return True
    for surface in surfaces:
        text = _visible_text(surface).casefold()
        if not any(marker in text for marker in _AUTH_CONTINUE_TEXT_MARKERS):
            continue
        # 密码 / 验证码输入框可见时，交给 `_enter_auth_if_present` 先填写，
        # 不能按文案误点空表单上的「下一步」（多语言验证页同样适用）。
        if _has_visible_auth_input(surface):
            continue
        for label in (
            "Verify it's you",
            "Verify it’s you",
            "Verify your identity",
            "Verify identity",
            "Verify",
            "Continue",
            "Confirm",
            "Next",
            "下一步",
            "继续",
            "确认",
            "验证身份",
            "Tiếp theo",
            "Tiếp tục",
            "Xác minh",
            "Xác minh danh tính của bạn",
            "Xác minh danh tính",
            "Suivant",
            "Continuer",
            "Vérifier",
            "Weiter",
            "Bestätigen",
            "Siguiente",
            "Continuar",
            "Verificar",
            "Avançar",
            "次へ",
            "続行",
            "確認",
            "다음",
            "계속",
            "확인",
            "Продолжить",
            "Подтвердить",
            "التالي",
            "متابعة",
            "ถัดไป",
            "ยืนยัน",
            "Lanjutkan",
            "Verifikasi",
        ):
            if _click_text(surface, label, contains=False):
                return True
        # 英文验证入口的按钮文案可能带标点或上下文，精确文案未命中时
        # 只在已确认处于验证页的 surface 内做包含匹配。
        if _click_text(surface, "Verify it", contains=True):
            return True

    # 语言无关兜底：Google 账户确认中间页（无密码/验证码输入框、非人机验证/账号选择页）
    for surface in surfaces:
        try:
            url = safe_url(surface).casefold()
        except Exception:
            url = ""
        if "accounts.google.com" not in url:
            continue
        if "recaptcha" in url or "captcha" in url or "accountchooser" in url:
            continue
        if _has_visible_auth_input(surface):
            continue
        if _click_selector(
            surface,
            '#identifierNext button, #identifierNext, '
            '#passwordNext button, #passwordNext, '
            '#totpNext button, #totpNext, '
            '[data-id="continue"], '
            'main button[type="submit"], '
            'main button[jsname="LgbsSe"], '
            'main [role="button"][jsname="LgbsSe"]',
        ):
            return True
    return False


def _is_tel_totp_candidate_url(url_folded: str) -> bool:
    """仅在 accounts.google.com 挑战页允许回退匹配 input[type="tel"]，避开 Payments 表单。"""
    if "accounts.google.com" not in url_folded:
        return False
    return not any(
        blocked in url_folded
        for blocked in (
            "challenge/iap",
            "challenge/pwd",
            "challenge/recaptcha",
            "accountchooser",
            "/identifier",
        )
    )


def _enter_auth_if_present(page, password: str, totp_secret: str) -> str:
    """扫描全部 tab / iframe，输入密码或 TOTP。"""
    surfaces = _surfaces(page)
    for surface in surfaces:
        try:
            url = safe_url(surface).casefold()
        except Exception:
            url = ""
        try:
            if surface.ele('css:input[type="password"]', timeout=0.1):
                if (
                    "payments.google.com" in url
                    and hasattr(surface, "run_js")
                    and not _has_visible_password_input(surface)
                ):
                    continue
                if enter_password(surface, password, timeout=2):
                    return "password"
        except Exception:
            pass
    if totp_secret:
        for surface in surfaces:
            try:
                url = safe_url(surface).casefold()
            except Exception:
                url = ""
            if "challenge/selection" in url or "challenge/choose" in url:
                try:
                    if enter_totp(surface, totp_secret, timeout=3):
                        return "totp"
                except Exception:
                    pass
        for surface in surfaces:
            try:
                url = safe_url(surface).casefold()
            except Exception:
                url = ""
            totp_locator = (
                'css:#totpPin, input[name="totpPin"], '
                'input[autocomplete="one-time-code"]'
            )
            if "accounts.google.com" in url and (
                "challenge/totp" in url or "challenge/verify" in url
            ):
                totp_locator += ', input[type="tel"]:not(#phoneNumberId)'
            try:
                if surface.ele(totp_locator, timeout=0.1):
                    if enter_totp(surface, totp_secret, timeout=2):
                        return "totp"
            except Exception:
                pass
        for surface in surfaces:
            try:
                url = safe_url(surface).casefold()
            except Exception:
                url = ""
            if not _is_tel_totp_candidate_url(url):
                continue
            try:
                if surface.ele('css:input[type="tel"]:not(#phoneNumberId)', timeout=0.1):
                    if enter_totp(surface, totp_secret, timeout=2):
                        return "totp"
            except Exception:
                pass
    return ""


def _authenticate_until(
    page,
    password: str,
    totp_secret: str,
    *,
    timeout: float,
    frame_pattern: str = "",
    cancel_token=None,
):
    """处理密码 / TOTP / 确认弹窗，直到目标 iframe 出现。"""
    deadline = time.monotonic() + timeout
    attempts = 0
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return None
        if frame_pattern:
            frame = _find_frame(page, frame_pattern, timeout=0.1)
            if frame:
                return frame
        auth_kind = _enter_auth_if_present(page, password, totp_secret)
        if auth_kind:
            attempts += 1
            logger.info("[payments] 已提交重验证输入: %s (attempt=%s)", auth_kind, attempts)
            time.sleep(2.0)
            continue
        if _click_auth_continue(page):
            time.sleep(1.0)
            continue
        time.sleep(0.5)
    return None


def _current_page_urls(page) -> list[str]:
    """收集当前 page 及全部 tab/iframe URL（去重，忽略读取失败）。"""
    urls: list[str] = []

    def add(url: str) -> None:
        raw = str(url or "").strip()
        if raw and raw not in urls:
            urls.append(raw)

    try:
        add(safe_url(page))
    except Exception:
        pass
    for surface in _surfaces(page):
        try:
            add(safe_url(surface))
        except Exception:
            continue
    return urls


def _needs_auth_handling_before_wrapper_fallback(urls: list[str]) -> bool:
    """当前已落到重验证/登录挑战/Settings/signup 时，不能再跳去首页覆盖现场。"""
    for raw in urls:
        url = (raw or "").casefold()
        if "reauthprompt" in url:
            return True
        if "accounts.google.com" in url and any(
            marker in url
            for marker in (
                "/challenge/",
                "/signin/v2/challenge",
                "/v3/signin/challenge",
                "/signin/reauth",
                "/accountchooser",
            )
        ):
            return True
        if "payments.google.com" in url and any(
            marker in url
            for marker in (
                "/gp/w/home/settings",
                "/embed_settings",
                "/embedded_settings",
                "/gp/w/home/signup",
            )
        ):
            return True
    return False


def _is_on_payments_settings(page, current_url_folded: str = "") -> bool:
    """判断当前是否已处于 Payments Settings 页（不含 reauthprompt）。"""
    try:
        url_folded = current_url_folded or safe_url(page).casefold()
    except Exception:
        url_folded = ""
    if "payments.google.com" not in url_folded or "reauthprompt" in url_folded:
        return False
    if "/home/settings" in url_folded:
        return True
    return bool(_settings_frames(page))


def _navigate_payments_wrapper(page, route: str, authuser: str = "", cancel_token=None) -> str:
    """打开 Payments 包装页并尽量解析当前 /u/{n}/ 索引。"""
    if cancel_token is not None and cancel_token.is_cancelled:
        return authuser
    path = route.lstrip("/")
    # Settings 常量本身是完整包装路径 /gp/w/home/settings；调用方也会传
    # home/signup 这类相对路由。统一去掉包装前缀，避免拼成
    # /gp/w/gp/w/home/settings。
    if path.startswith("gp/w/"):
        path = path[len("gp/w/"):]
    if authuser:
        url = with_google_hl(f"{PAYMENTS_BASE_URL}/gp/w/u/{authuser}/{path}")
    else:
        url = with_google_hl(f"{PAYMENTS_BASE_URL}/gp/w/{path}")
    safe_navigate(page, url, min_wait=2.0, timeout=30)
    urls = _current_page_urls(page)
    resolved = extract_authuser(*urls)
    if resolved:
        return resolved
    # 如果当前页已经在重验证挑战或 Settings/signup 上，保留现场，交给
    # `_settings_snapshot_for` 先完成验证，避免再跳 `/payments/home` 把
    # reauthprompt 的继续参数覆盖成 `/home/activity` 或造成重复跳转。
    if _needs_auth_handling_before_wrapper_fallback(urls):
        return authuser
    # 某些会话下 /gp/w/home/settings 不直接重定向，先访问消费入口再重试。
    safe_navigate(page, with_google_hl(f"{PAYMENTS_BASE_URL}/payments/home"), min_wait=2.0, timeout=30)
    urls = _current_page_urls(page)
    resolved = extract_authuser(*urls)
    if resolved:
        # 首页只用于解析当前登录账号索引；最终必须回到调用方请求的
        # Settings/signup/wipeout 目标页，否则后续 iframe 永远不会出现。
        resolved_url = with_google_hl(f"{PAYMENTS_BASE_URL}/gp/w/u/{resolved}/{path}")
        safe_navigate(page, resolved_url, min_wait=2.0, timeout=30)
        return resolved
    return authuser


def _settings_snapshot_for(
    page,
    password: str,
    totp_secret: str,
    authuser: str = "",
    cancel_token=None,
) -> tuple[PaymentsSettingsSnapshot, str]:
    """加载 Settings iframe 并处理可能出现的 TOTP 验证。"""
    authuser = _navigate_payments_wrapper(page, PAYMENTS_SETTINGS_PATH, authuser, cancel_token)
    if _is_no_profile_landing(page):
        return PaymentsSettingsSnapshot(raw_text="No payments profile"), authuser
    frame = _find_settings_frame(
        page,
        timeout=12,
        cancel_token=cancel_token,
        stop_on_interrupt=True,
    )

    # Settings 可能先显示重验证页（Google 会自动跳转 /reauthprompt 进入
    # accounts.google.com 的密码 / TOTP 挑战，且界面语言可能不是英语）。
    # 验证完成后 Google 往往落到 Activity 而不是 Settings，需要再主动进入
    # Settings；因此持续扫描全部 frame，而不是锁定第一个 iframe 引用。
    start_time = time.monotonic()
    deadline = start_time + 60.0
    max_deadline = start_time + 150.0
    next_auth_action = 0.0
    auth_attempts = 0
    signed_out_checks = 0
    auth_recovery_pending = False

    def _extend_deadline(seconds: float = 30.0) -> None:
        nonlocal deadline
        deadline = min(max_deadline, max(deadline, time.monotonic() + seconds))

    while not frame and time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            break
        if _is_no_profile_landing(page):
            return PaymentsSettingsSnapshot(raw_text="No payments profile"), authuser
        current_url = safe_url(page)
        current_url_folded = current_url.casefold()
        if "accounts.google.com" in current_url_folded:
            if "challenge/recaptcha" in current_url_folded:
                raise PaymentsProtocolError(
                    "Google 触发人机验证 (reCAPTCHA)，请先打开远程桌面 (noVNC) 完成登录后重试"
                )
            if "accountchooser" in current_url_folded or "signin" in current_url_folded:
                page_text = _visible_text(page).casefold()
                if any(marker in page_text for marker in _SIGNED_OUT_MARKERS):
                    signed_out_checks += 1
                    if signed_out_checks >= 2:
                        raise PaymentsProtocolError(
                            "Google 登录态已退出，请先重新登录该账号后再执行切换美国地区"
                        )
        elif _has_expired_settings_iframe_session(page):
            signed_out_checks += 1
            if signed_out_checks >= 2:
                raise PaymentsProtocolError(
                    "Google 登录态已退出，请先重新登录该账号后再执行切换美国地区"
                )
        now = time.monotonic()
        # 重验证提交后，先等 Google 离开 accounts.google.com 回到 payments；
        # 若落到 /home/activity（reauthprompt 默认继续路由），再显式回到 Settings。
        if auth_recovery_pending and "accounts.google.com" not in current_url_folded:
            if "payments.google.com" in current_url_folded and "reauthprompt" not in current_url_folded:
                _extend_deadline(30.0)
                if not _is_on_payments_settings(page, current_url_folded):
                    authuser = _navigate_payments_wrapper(
                        page,
                        PAYMENTS_SETTINGS_PATH,
                        authuser,
                        cancel_token,
                    )
                    auth_recovery_pending = False
                    frame = _find_settings_frame(
                        page, timeout=1.0, cancel_token=cancel_token
                    )
                    continue
                auth_recovery_pending = False
        if now >= next_auth_action:
            clicked = _click_on_any(page, "Verify to see payments info")
            if _click_auth_continue(page):
                clicked = True
            auth_kind = _enter_auth_if_present(page, password, totp_secret)
            if auth_kind:
                auth_attempts += 1
                auth_recovery_pending = True
                _extend_deadline(30.0)
                logger.info(
                    "[payments] Settings 重验证输入: %s (attempt=%s)",
                    auth_kind,
                    auth_attempts,
                )
                next_auth_action = time.monotonic() + 2.5
                # 验证完成后 continue 往往是 reauthprompt 的水位参数
                # （例如 rtrp=/home/activity），页面会落到 Activity 而非
                # Settings。等认证页稳定后重新进入 Settings 包装路由。
                time.sleep(1.0)
                frame = _find_settings_frame(
                    page, timeout=1.0, cancel_token=cancel_token
                )
                current_url = safe_url(page).casefold()
                if (
                    not frame
                    and "payments.google.com" in current_url
                    and "accounts.google.com" not in current_url
                    and "reauthprompt" not in current_url
                ):
                    _extend_deadline(30.0)
                    if not _is_on_payments_settings(page, current_url):
                        authuser = _navigate_payments_wrapper(
                            page,
                            PAYMENTS_SETTINGS_PATH,
                            authuser,
                            cancel_token,
                        )
                    auth_recovery_pending = False
                    continue
                continue
            if clicked:
                _extend_deadline(30.0)
                next_auth_action = time.monotonic() + 2.0
                time.sleep(0.5)
                continue
            next_auth_action = time.monotonic() + 1.0
        frame = _find_settings_frame(page, timeout=1.0, cancel_token=cancel_token)

    if not frame:
        if (
            (cancel_token is None or not cancel_token.is_cancelled)
            and _is_on_payments_settings(page)
        ):
            frame = _find_settings_frame(
                page,
                timeout=15.0,
                cancel_token=cancel_token,
                stop_on_interrupt=True,
            )
            if not frame and _is_no_profile_landing(page):
                return PaymentsSettingsSnapshot(raw_text="No payments profile"), authuser

    if not frame:
        try:
            failed_url = urlsplit(safe_url(page))
            failed_display = f"{failed_url.netloc}{failed_url.path}"
        except Exception:
            failed_display = ""
        settings_frame_count = len(_settings_frames(page))
        parts: list[str] = []
        if failed_display:
            parts.append(f"当前页面: {failed_display}")
        if settings_frame_count:
            parts.append(f"embedded_settings iframe={settings_frame_count}")
        detail = f"（{'，'.join(parts)}）" if parts else ""
        raise PaymentsProtocolError(f"Payments Settings iframe 未加载{detail}")

    try:
        resolved_authuser = extract_authuser(safe_url(frame))
        if resolved_authuser:
            authuser = resolved_authuser
    except Exception:
        pass

    deadline = time.monotonic() + 20
    snippet = ""
    dom_snapshot: PaymentsSettingsSnapshot | None = None
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            break
        snippet = _visible_text(frame)
        if _is_settings_content(snippet):
            break
        dom_snapshot = _extract_settings_dom_snapshot(frame)
        if dom_snapshot is not None:
            break
        time.sleep(0.75)
        refreshed = _find_settings_frame(page, timeout=1.0)
        if refreshed:
            frame = refreshed

    if not snippet:
        snippet = _visible_text(frame)
    snapshot = parse_settings_text(snippet)
    if dom_snapshot is None and (not snapshot.country_code or not snapshot.profile_id):
        dom_snapshot = _extract_settings_dom_snapshot(frame)
    if dom_snapshot is not None:
        snapshot = PaymentsSettingsSnapshot(
            country_code=dom_snapshot.country_code or snapshot.country_code,
            country_name=dom_snapshot.country_name or snapshot.country_name,
            profile_id=dom_snapshot.profile_id or snapshot.profile_id,
            raw_text=snapshot.raw_text or snippet,
        )
    if (
        not snapshot.has_profile
        and (
            any(marker in snippet.casefold() for marker in _SETTINGS_VERIFY_MARKERS)
            or _is_payments_reauth_prompt(page)
            or _is_payments_reauth_prompt(frame)
        )
    ):
        raise PaymentsProtocolError("Google 要求重新验证后才能读取 Payments Settings")
    return snapshot, authuser


def _activate_xhr_capture(frame, pattern: str) -> bool:
    js = _XHR_CAPTURE_HOOK.replace("__ACC_OPS_PATTERN__", json.dumps(pattern))
    try:
        return bool(frame.run_js(js))
    except Exception:
        return False


def _read_seen_requests(frame) -> list[dict[str, str]]:
    if not hasattr(frame, "run_js"):
        return []
    try:
        raw = frame.run_js(
            "return window.__accopsPaymentsCaptureState "
            "? (window.__accopsPaymentsCaptureState.seen || []) : []"
        )
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    rows: list[dict[str, str]] = []
    for item in raw:
        if isinstance(item, dict):
            raw_url = str(item.get("url") or "")
            path = urlsplit(raw_url).path or raw_url
            rows.append(
                {
                    "kind": str(item.get("kind") or ""),
                    "method": str(item.get("method") or ""),
                    "path": path,
                }
            )
    return rows


def _read_capture(frame) -> CapturedRequest | None:
    try:
        raw = frame.run_js(
            "return window.__accopsPaymentsCaptureState "
            "? window.__accopsPaymentsCaptureState.capture : null"
        )
    except Exception:
        return None
    if not isinstance(raw, dict):
        return None
    try:
        return CapturedRequest.from_raw(raw)
    except PaymentsProtocolError:
        return None


def _set_capture_block(frame, block: bool) -> None:
    try:
        frame.run_js(
            "if (window.__accopsPaymentsCaptureState) { "
            "window.__accopsPaymentsCaptureState.block = %s; "
            "window.__accopsPaymentsCaptureState.capture = null; }"
            % ("true" if block else "false")
        )
    except Exception:
        pass


def _wait_capture(
    frame,
    pattern: str,
    *,
    timeout: float = 20.0,
    trigger=None,
    cancel_token=None,
) -> CapturedRequest | None:
    _activate_xhr_capture(frame, pattern)
    if trigger:
        trigger()
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return None
        captured = _read_capture(frame)
        if captured:
            return captured
        time.sleep(0.25)
    return None


def _payments_api(page) -> PaymentsAPI:
    try:
        records = page.cookies(all_domains=True)
    except Exception:
        records = []
    try:
        user_agent = str(page.user_agent or "")
    except Exception:
        user_agent = ""
    if not user_agent:
        try:
            user_agent = str(page.run_js("return navigator.userAgent") or "")
        except Exception:
            user_agent = ""
    return PaymentsAPI(cookie_jar_from_records(records), user_agent=user_agent)


def _safe_frame_url(surface) -> str:
    try:
        return str(safe_url(surface) or "")
    except Exception:
        return ""


def _safe_frame_html(surface) -> str:
    try:
        return str(getattr(surface, "html", "") or "")
    except Exception:
        return ""


def _sleep_cancellable(seconds: float, cancel_token=None, *, step: float = 0.5) -> bool:
    """按小步休眠，若期间被取消则立即返回 False。"""
    deadline = time.monotonic() + max(0.0, seconds)
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return False
        remaining = deadline - time.monotonic()
        time.sleep(min(step, max(0.0, remaining)))
    return not (cancel_token is not None and cancel_token.is_cancelled)


def _choose_wipeout_reason(frame) -> None:
    if hasattr(frame, "ele"):
        try:
            selector = (
                frame.ele('css:.jfk-select[data-name="closureReasonSelector"]', timeout=2)
                or frame.ele('css:[data-id="confirmationForm-1.closureReasonSelector"]', timeout=2)
            )
        except Exception:
            selector = None
        if selector:
            try:
                selector.click()
            except Exception:
                selector = None
        if not selector and hasattr(frame, "run_js"):
            try:
                frame.run_js(
                    """
                    return (function() {
                      var selector = document.querySelector(
                        '.jfk-select[data-name="closureReasonSelector"], ' +
                        '[data-id="confirmationForm-1.closureReasonSelector"]'
                      );
                      if (!selector || !selector.getClientRects().length) return false;
                      selector.scrollIntoView && selector.scrollIntoView({block: 'center'});
                      selector.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                      selector.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                      selector.click();
                      return true;
                    })()
                    """
                )
            except Exception:
                return
        time.sleep(0.4)
        try:
            option = frame.ele('css:[data-value="WIPEOUT_REASON_DECLINE_TO_STATE"]', timeout=2)
        except Exception:
            option = None
        if option:
            try:
                option.click()
                return
            except Exception:
                pass
    elif hasattr(frame, "run_js"):
        try:
            frame.run_js(
                """
                return (function() {
                  var selector = document.querySelector(
                    '.jfk-select[data-name="closureReasonSelector"], ' +
                    '[data-id="confirmationForm-1.closureReasonSelector"]'
                  );
                  if (!selector || !selector.getClientRects().length) return false;
                  selector.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                  selector.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                  selector.click();
                  return true;
                })()
                """
            )
        except Exception:
            return
        time.sleep(0.4)
    if not hasattr(frame, "run_js"):
        return
    try:
        frame.run_js(
            """
            return (function() {
              var option = document.querySelector('[data-value="WIPEOUT_REASON_DECLINE_TO_STATE"]');
              if (option) {
                option.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                option.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                option.click();
                return true;
              }
              return false;
            })()
            """
        )
    except Exception:
        pass


def _inspect_wipeout_frame(frame) -> dict[str, Any]:
    """检查 `/wipeout?` iframe 当前是正常关闭表单还是有效订阅拦截弹窗。"""
    default = {
        "status": "loading",
        "has_google_ads": False,
        "services": [],
        "non_ads_services": [],
        "text": "",
        "links": [],
    }
    if not hasattr(frame, "run_js"):
        return default
    markers = [marker.casefold() for marker in _WIPEOUT_BLOCKED_MARKERS if marker]
    js = r"""
    return (function(blockedMarkers) {
      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
        return true;
      }
      function anyVisible(sel) {
        var nodes = document.querySelectorAll(sel);
        for (var i = 0; i < nodes.length; i++) {
          if (isVisible(nodes[i])) return true;
        }
        return false;
      }
      var hasReason = anyVisible(
        '.jfk-select[data-name="closureReasonSelector"], ' +
        '[data-id="confirmationForm-1.closureReasonSelector"]'
      );
      var hasConfirmForm = anyVisible('[data-id="confirmationForm-1"]');
      var hasErrorForm = anyVisible('[data-id="errorForm-1"], [data-id="errorDialogButtonsForm-2"]');
      var text = ((document.body && (document.body.innerText || document.body.textContent)) || '').trim();
      var folded = text.toLowerCase();
      var hasBlockedText = false;
      for (var m = 0; m < blockedMarkers.length; m++) {
        if (blockedMarkers[m] && folded.indexOf(blockedMarkers[m]) !== -1) {
          hasBlockedText = true;
          break;
        }
      }
      var links = [];
      var anchors = document.querySelectorAll('a[href]');
      for (var a = 0; a < anchors.length; a++) {
        if (!isVisible(anchors[a])) continue;
        var href = anchors[a].getAttribute('href') || anchors[a].href || '';
        if (href && links.indexOf(href) === -1) links.push(href);
      }
      return {
        has_reason: hasReason,
        has_confirm_form: hasConfirmForm,
        has_error_form: hasErrorForm,
        has_blocked_text: hasBlockedText,
        text: text,
        links: links
      };
    })(__MARKERS__)
    """.replace("__MARKERS__", json.dumps(markers))
    try:
        raw = frame.run_js(js)
    except Exception:
        return {**default, "status": "lost"}
    if not isinstance(raw, dict):
        return default

    has_reason = bool(raw.get("has_reason"))
    has_confirm_form = bool(raw.get("has_confirm_form"))
    has_error_form = bool(raw.get("has_error_form"))
    has_blocked_text = bool(raw.get("has_blocked_text"))
    text = str(raw.get("text") or "").strip()
    folded = text.casefold()
    links = [str(item) for item in (raw.get("links") or []) if item]

    if has_reason or (has_confirm_form and not has_error_form):
        return {
            **default,
            "status": "ready",
            "text": text,
            "links": links,
        }

    if has_error_form or has_blocked_text:
        has_google_ads = (
            "google ads" in folded
            or "adwords" in folded
            or any(
                token in link.casefold()
                for link in links
                for token in ("google-ads", "adwords", "ads.google.com")
            )
        )
        services: list[str] = []
        if has_google_ads:
            services.append("Google Ads")
        for name in _NON_ADS_KNOWN_SERVICES:
            if name.casefold() in folded and name not in services:
                services.append(name)
        non_ads_services = [svc for svc in services if svc != "Google Ads"]
        return {
            "status": "blocked",
            "has_google_ads": has_google_ads,
            "services": services,
            "non_ads_services": non_ads_services,
            "text": text,
            "links": links,
        }

    return {
        **default,
        "status": "loading",
        "text": text,
        "links": links,
    }


def _wait_wipeout_state(frame, *, timeout: float = 15.0, cancel_token=None) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last_state = {
        "status": "loading",
        "has_google_ads": False,
        "services": [],
        "non_ads_services": [],
        "text": "",
        "links": [],
    }
    while True:
        if cancel_token is not None and cancel_token.is_cancelled:
            return {**last_state, "status": "cancelled"}
        state = _inspect_wipeout_frame(frame)
        last_state = state
        if state["status"] in ("ready", "blocked", "lost"):
            return state
        if time.monotonic() >= deadline:
            return last_state
        time.sleep(0.3)


def _build_ads_settings_url(*, authuser: str = "", ocid: str = "") -> str:
    params: dict[str, str] = {}
    if ocid:
        params["ocid"] = str(ocid).strip()
    params["hl"] = "en"
    if authuser:
        params["authuser"] = str(authuser).strip()
    return f"{_ADS_SETTINGS_URL}?{urlencode(params)}"


def _extract_query_param(url: str, name: str) -> str:
    try:
        values = parse_qs(urlsplit(url or "").query).get(name) or []
        return str(values[0]).strip() if values else ""
    except Exception:
        return ""


def _is_ads_reactivate_text(text: str) -> bool:
    folded = re.sub(r"\s+", " ", text or "").strip().casefold()
    if not folded:
        return False
    return any(marker in folded for marker in _ADS_REACTIVATE_MARKERS)


def _is_ads_canceled_text(header_text: str, editor_text: str = "") -> bool:
    header_folded = re.sub(r"\s+", " ", header_text or "").strip().casefold()
    if header_folded and re.search(r"\bcancell?ed\b", header_folded):
        return True
    for candidate in (header_text, editor_text):
        folded = re.sub(r"\s+", " ", candidate or "").strip().casefold()
        if folded and any(marker in folded for marker in _ADS_CANCELED_STATUS_MARKERS):
            return True
    return False


def _is_ads_panel_already_canceled(panel: dict[str, Any]) -> bool:
    if _is_ads_reactivate_text(str(panel.get("btn_yes_text") or "")):
        return True
    return _is_ads_canceled_text(
        str(panel.get("header_text") or ""),
        str(panel.get("editor_text") or ""),
    )


def _read_ads_status_panel(surface) -> dict[str, Any]:
    """读取 Google Ads 账号设置页中的 `<account-status-editor>` 与确认弹窗状态。"""
    default = {
        "present": False,
        "expanded": False,
        "header_text": "",
        "editor_text": "",
        "btn_yes_visible": False,
        "btn_yes_text": "",
        "dialog_open": False,
        "dialog_text": "",
        "dialog_cancel_visible": False,
        "dialog_cancel_text": "",
        "dialog_keep_visible": False,
    }
    if not hasattr(surface, "run_js"):
        return default
    confirm_texts = [text.strip().casefold() for text in _ADS_CONFIRM_CANCEL_TEXTS if text and text.strip()]
    js = r"""
    return (function(confirmTexts) {
      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
        return true;
      }
      function cleanText(el) {
        return ((el && (el.innerText || el.textContent)) || '').replace(/\s+/g, ' ').trim();
      }
      var editor = document.querySelector('account-status-editor');
      var header = editor ? editor.querySelector('.header[role="button"], .header') : null;
      var btnYes = editor ? editor.querySelector('material-button.btn-yes, .btn-yes') : null;
      var panel = editor ? editor.querySelector('material-expansionpanel') : null;
      var expanded = false;
      if (header) {
        var ariaExp = header.getAttribute('aria-expanded');
        if (ariaExp === 'true') expanded = true;
        else if (ariaExp === 'false') expanded = false;
        else expanded = !header.classList.contains('closed');
      }
      if (!expanded && btnYes && isVisible(btnYes)) {
        expanded = true;
      }
      if (!expanded && panel && panel.getAttribute('expanded') !== null) {
        expanded = true;
      }
      var dialog = null;
      var dialogCancelBtn = null;
      var dialogKeepBtn = null;
      var dialogs = document.querySelectorAll('material-dialog, [role="dialog"]');
      for (var i = 0; i < dialogs.length; i++) {
        var candidate = dialogs[i];
        if (!isVisible(candidate)) continue;
        var cBtn = candidate.querySelector('material-button.cancel-button, .cancel-button');
        var kBtn = candidate.querySelector('material-button.keep-button, .keep-button');
        if ((cBtn && isVisible(cBtn)) || (kBtn && isVisible(kBtn))) {
          dialog = candidate;
          dialogCancelBtn = cBtn;
          dialogKeepBtn = kBtn;
          break;
        }
      }
      if (!dialog) {
        for (var j = 0; j < dialogs.length; j++) {
          var fallbackDialog = dialogs[j];
          if (!isVisible(fallbackDialog)) continue;
          var buttons = fallbackDialog.querySelectorAll('material-button, button, [role="button"]');
          for (var b = 0; b < buttons.length; b++) {
            if (!isVisible(buttons[b])) continue;
            var label = cleanText(buttons[b]).toLowerCase();
            if (confirmTexts.indexOf(label) !== -1) {
              dialog = fallbackDialog;
              dialogCancelBtn = buttons[b];
              break;
            }
          }
          if (dialog) break;
        }
      }
      return {
        present: !!(editor && isVisible(editor)),
        expanded: expanded,
        header_text: cleanText(header),
        editor_text: cleanText(editor),
        btn_yes_visible: !!(btnYes && isVisible(btnYes)),
        btn_yes_text: cleanText(btnYes),
        dialog_open: !!dialog,
        dialog_text: cleanText(dialog),
        dialog_cancel_visible: !!(dialogCancelBtn && isVisible(dialogCancelBtn)),
        dialog_cancel_text: cleanText(dialogCancelBtn),
        dialog_keep_visible: !!(dialogKeepBtn && isVisible(dialogKeepBtn))
      };
    })(__CONFIRM_TEXTS__)
    """.replace("__CONFIRM_TEXTS__", json.dumps(confirm_texts))
    try:
        raw = surface.run_js(js)
    except Exception:
        return default
    if not isinstance(raw, dict):
        return default
    return {**default, **raw}


def _extract_ads_selectaccount_urls(surface, *, authuser: str = "") -> list[str]:
    """在 Google Ads 多账号选择页提取未撤销账号的设置页 URL 列表。"""
    if not hasattr(surface, "run_js"):
        return []
    canceled_markers = [
        "canceled",
        "cancelled",
        "已撤销",
        "已撤銷",
        "已取消",
        "キャンセル済み",
        "취소됨",
        "đã hủy",
        "đã bị hủy",
        "annulé",
        "gekündigt",
        "cancelada",
        "отменен",
        "отменён",
    ]
    js = r"""
    return (function(canceledMarkers) {
      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!r || r.width <= 0 || r.height <= 0) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
        return true;
      }
      var items = [];
      var nodes = document.querySelectorAll('a[href*="ocid="], [data-ocid]');
      for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (!isVisible(el)) continue;
        var row = el.closest ? (el.closest('tr, li, [role="listitem"], [role="row"], .account-row') || el) : el;
        var text = ((row.innerText || row.textContent) || '').replace(/\s+/g, ' ').trim();
        var folded = text.toLowerCase();
        var isCanceled = false;
        for (var m = 0; m < canceledMarkers.length; m++) {
          if (folded.indexOf(canceledMarkers[m]) !== -1) {
            isCanceled = true;
            break;
          }
        }
        items.push({
          href: el.getAttribute('href') || el.href || '',
          ocid: el.getAttribute('data-ocid') || '',
          canceled: isCanceled,
          text: text
        });
      }
      return items;
    })(__MARKERS__)
    """.replace("__MARKERS__", json.dumps(canceled_markers))
    try:
        raw = surface.run_js(js)
    except Exception:
        return []
    if not isinstance(raw, list):
        return []
    urls: list[str] = []
    seen_ocids: set[str] = set()
    for item in raw:
        if not isinstance(item, dict) or item.get("canceled"):
            continue
        ocid = str(item.get("ocid") or "").strip()
        href = str(item.get("href") or "").strip()
        if not ocid and href:
            ocid = _extract_query_param(href, "ocid")
        if not ocid or ocid in seen_ocids:
            continue
        seen_ocids.add(ocid)
        resolved_authuser = extract_authuser(href) or authuser
        urls.append(_build_ads_settings_url(authuser=resolved_authuser, ocid=ocid))
    return urls


def _click_ads_cancel_trigger(tab) -> bool:
    if _click_selector(tab, "account-status-editor material-button.btn-yes, account-status-editor .btn-yes"):
        return True
    return _click_text_within(
        tab,
        "account-status-editor",
        _ADS_CANCEL_TRIGGER_TEXTS,
        exclude_selectors=("material-button.keep-button", ".keep-button"),
    )


def _click_ads_confirm_cancel(tab) -> bool:
    if _click_selector(
        tab,
        "material-dialog material-button.cancel-button, "
        '[role="dialog"] material-button.cancel-button, '
        "material-dialog .cancel-button",
    ):
        return True
    return _click_text_within(
        tab,
        'material-dialog, [role="dialog"]',
        _ADS_CONFIRM_CANCEL_TEXTS,
        exclude_selectors=("material-button.keep-button", ".keep-button"),
    )


def _cancel_single_google_ads_account(
    tab,
    password: str,
    totp_secret: str,
    *,
    authuser: str = "",
    cancel_token=None,
    allow_selectaccount: bool = True,
) -> str:
    """在当前 Google Ads 标签页撤销单个账号。

    返回状态：
    - `"canceled"`: 已点击撤销并验证状态变为已撤销
    - `"already_canceled"`: 账号已处于撤销状态（跳过且不点击重新激活）
    - `"selectaccount"`: 落到 Google Ads 多账号选择页，由上层逐个进入
    - `"cancelled"`: 外部取消令牌已触发
    """
    deadline = time.monotonic() + 60.0
    redirected_ocids: set[str] = set()
    login_clicked = False
    panel = _read_ads_status_panel(tab)

    while not panel["present"] and time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return "cancelled"
        current_url = _safe_frame_url(tab)
        folded_url = current_url.casefold()
        if "accounts.google.com" in folded_url:
            if "challenge/recaptcha" in folded_url:
                raise PaymentsProtocolError(
                    "Google Ads 触发人机验证 (reCAPTCHA)，请先打开远程桌面 (noVNC) 完成后重试"
                )
            auth_kind = _enter_auth_if_present(tab, password, totp_secret)
            if auth_kind:
                deadline = max(deadline, time.monotonic() + 30.0)
                time.sleep(2.0)
                continue
            if _click_auth_continue(tab):
                deadline = max(deadline, time.monotonic() + 20.0)
                time.sleep(1.5)
                continue
        elif allow_selectaccount and "selectaccount" in folded_url:
            if not _sleep_cancellable(1.5, cancel_token):
                return "cancelled"
            return "selectaccount"
        elif "ads.google.com" in folded_url:
            if "/aw/" in folded_url and "/aw/settings/account" not in folded_url:
                ocid = _extract_query_param(current_url, "ocid")
                if ocid and ocid not in redirected_ocids:
                    redirected_ocids.add(ocid)
                    resolved_authuser = extract_authuser(current_url) or authuser
                    safe_navigate(
                        tab,
                        _build_ads_settings_url(authuser=resolved_authuser, ocid=ocid),
                        min_wait=2.0,
                        timeout=30,
                    )
                    panel = _read_ads_status_panel(tab)
                    continue
            elif (
                not login_clicked
                and ("/intl/" in folded_url or "/home" in folded_url)
                and _click_selector(tab, 'a[href*="ads.google.com/nav/login"]')
            ):
                login_clicked = True
                time.sleep(2.0)
                panel = _read_ads_status_panel(tab)
                continue
        panel = _read_ads_status_panel(tab)
        if panel["present"]:
            break
        time.sleep(0.75)

    if not panel["present"]:
        current_url = _safe_frame_url(tab)
        raise PaymentsProtocolError(
            f"Google Ads 账号设置页未加载出账号状态面板（当前页面: {current_url or '未知'}）"
        )

    if _is_ads_panel_already_canceled(panel):
        logger.info("[payments] Google Ads 账号已是撤销状态，跳过撤销")
        return "already_canceled"

    if not panel["expanded"]:
        _click_selector(tab, 'account-status-editor .header[role="button"], account-status-editor .header')
        expand_deadline = time.monotonic() + 8.0
        while time.monotonic() < expand_deadline:
            if cancel_token is not None and cancel_token.is_cancelled:
                return "cancelled"
            panel = _read_ads_status_panel(tab)
            if _is_ads_panel_already_canceled(panel):
                return "already_canceled"
            if panel["expanded"] and panel["btn_yes_visible"]:
                break
            time.sleep(0.3)

    if _is_ads_panel_already_canceled(panel):
        logger.info("[payments] Google Ads 账号展开后确认为已撤销状态，跳过撤销")
        return "already_canceled"

    dialog_ready = False
    for trigger_attempt in range(2):
        if cancel_token is not None and cancel_token.is_cancelled:
            return "cancelled"
        if trigger_attempt > 0:
            panel = _read_ads_status_panel(tab)
            if _is_ads_panel_already_canceled(panel):
                return "already_canceled"
            if panel["dialog_open"] or panel["dialog_cancel_visible"]:
                dialog_ready = True
                break
            if not panel["expanded"]:
                _click_selector(
                    tab,
                    'account-status-editor .header[role="button"], account-status-editor .header',
                )
                time.sleep(0.6)
        if not _click_ads_cancel_trigger(tab):
            if trigger_attempt == 0:
                time.sleep(1.0)
                continue
            raise PaymentsProtocolError("Google Ads 账号设置页未找到「撤销我的账号」按钮")

        dialog_deadline = time.monotonic() + 12.0
        while time.monotonic() < dialog_deadline:
            if cancel_token is not None and cancel_token.is_cancelled:
                return "cancelled"
            panel = _read_ads_status_panel(tab)
            if panel["dialog_open"] or panel["dialog_cancel_visible"]:
                dialog_ready = True
                break
            if _is_ads_panel_already_canceled(panel):
                return "canceled"
            if "accounts.google.com" in _safe_frame_url(tab).casefold():
                _enter_auth_if_present(tab, password, totp_secret)
                _click_auth_continue(tab)
            time.sleep(0.3)
        if dialog_ready:
            break

    if not dialog_ready:
        raise PaymentsProtocolError("点击「撤销我的账号」后未弹出确认撤销对话框")

    if not _click_ads_confirm_cancel(tab):
        raise PaymentsProtocolError("Google Ads 确认弹窗未找到「撤销账号」按钮")

    confirm_deadline = time.monotonic() + 25.0
    while time.monotonic() < confirm_deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            return "cancelled"
        if "accounts.google.com" in _safe_frame_url(tab).casefold():
            _enter_auth_if_present(tab, password, totp_secret)
            _click_auth_continue(tab)
        panel = _read_ads_status_panel(tab)
        if panel["present"] and not panel["dialog_open"] and _is_ads_panel_already_canceled(panel):
            logger.info("[payments] Google Ads 账号撤销成功: %s", panel.get("header_text") or "")
            return "canceled"
        time.sleep(0.5)

    raise PaymentsProtocolError(
        "已点击「撤销账号」，但 Google Ads 账号状态仍未变为已撤销，请打开远程桌面 (noVNC) 检查"
    )


def _cancel_google_ads_accounts(
    page,
    password: str,
    totp_secret: str,
    *,
    authuser: str = "",
    cancel_token=None,
) -> dict[str, int]:
    """打开 Google Ads 账号设置页并自动撤销所有仍有效的 Ads 账号。"""
    start_url = _build_ads_settings_url(authuser=authuser)
    created_tab = False
    tab = page
    if hasattr(page, "new_tab"):
        try:
            tab = page.new_tab()
            created_tab = True
        except Exception as exc:
            logger.warning("[payments] 创建 Google Ads 标签页失败，改用当前标签页: %s", exc)
            tab = page

    canceled = 0
    already_canceled = 0
    try:
        safe_navigate(tab, start_url, min_wait=2.0, timeout=30)
        outcome = _cancel_single_google_ads_account(
            tab,
            password,
            totp_secret,
            authuser=authuser,
            cancel_token=cancel_token,
            allow_selectaccount=True,
        )
        if outcome == "cancelled":
            raise PaymentsProtocolError("操作已被取消")
        if outcome == "canceled":
            canceled += 1
        elif outcome == "already_canceled":
            already_canceled += 1
        elif outcome == "selectaccount":
            account_urls = _extract_ads_selectaccount_urls(tab, authuser=authuser)
            if not account_urls:
                logger.info("[payments] Google Ads 账号列表中没有待撤销的有效账号")
                already_canceled += 1
            for account_url in account_urls[:10]:
                if cancel_token is not None and cancel_token.is_cancelled:
                    raise PaymentsProtocolError("操作已被取消")
                safe_navigate(tab, account_url, min_wait=2.0, timeout=30)
                sub_outcome = _cancel_single_google_ads_account(
                    tab,
                    password,
                    totp_secret,
                    authuser=authuser,
                    cancel_token=cancel_token,
                    allow_selectaccount=False,
                )
                if sub_outcome == "cancelled":
                    raise PaymentsProtocolError("操作已被取消")
                if sub_outcome == "canceled":
                    canceled += 1
                elif sub_outcome == "already_canceled":
                    already_canceled += 1
    finally:
        if created_tab:
            try:
                tab.close()
            except Exception:
                pass

    return {"canceled": canceled, "already_canceled": already_canceled}


def _click_close_profile_link(page) -> bool:
    """点击 Settings 页面底部的「关闭付款资料」入口（支持英文文案与 DOM 结构兜底）。"""
    if _click_on_any(page, "Close payments profile"):
        return True
    return any(
        _click_selector(surface, 'a.O7FmUb[jsname="hSRGPd"], a[href*="wipeout"]')
        for surface in _surfaces(page)
    )


def _wait_and_click_close_profile_link(
    page,
    password: str,
    totp_secret: str,
    *,
    timeout: float = _CLOSE_PROFILE_LINK_TIMEOUT,
    cancel_token=None,
) -> str:
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if cancel_token is not None and cancel_token.is_cancelled:
            return "cancelled"
        if _is_no_profile_landing(page):
            return "no_profile"
        if _click_close_profile_link(page):
            return "clicked"
        if time.monotonic() >= deadline:
            return "not_found"
        if _click_auth_continue(page):
            time.sleep(0.8)
            continue
        _enter_auth_if_present(page, password, totp_secret)
        time.sleep(0.5)


def _click_primary_action_button(frame) -> bool:
    """点击 Google Payments 对话框中的主操作按钮（语言无关兜底）。"""
    return _click_selector(
        frame,
        '.b3-primary-button, .jfk-button-action, .submit-button, button[type="submit"]',
    )


def _close_old_profile(
    page,
    password: str,
    totp_secret: str,
    *,
    authuser: str,
    cancel_token=None,
    tracker: StepTracker | None = None,
) -> tuple[str, int | None]:
    max_attempts = 4
    ads_cancel_attempted = False

    for attempt in range(max_attempts):
        if cancel_token is not None and cancel_token.is_cancelled:
            raise PaymentsProtocolError("操作已被取消")

        authuser = _navigate_payments_wrapper(page, PAYMENTS_SETTINGS_PATH, authuser, cancel_token)
        link_status = _wait_and_click_close_profile_link(
            page,
            password,
            totp_secret,
            timeout=_CLOSE_PROFILE_LINK_TIMEOUT,
            cancel_token=cancel_token,
        )
        if link_status == "cancelled":
            raise PaymentsProtocolError("操作已被取消")
        if link_status == "no_profile":
            return authuser, None
        if link_status != "clicked":
            raise PaymentsProtocolError("Settings 页面未找到 Close payments profile")

        frame = _authenticate_until(
            page,
            password,
            totp_secret,
            timeout=65,
            frame_pattern="/wipeout?",
            cancel_token=cancel_token,
        )
        if not frame:
            raise PaymentsProtocolError("关闭 profile 的 wipeout iframe 未出现（可能重验证失败）")

        wipeout_state = _wait_wipeout_state(frame, timeout=15.0, cancel_token=cancel_token)
        if wipeout_state["status"] == "cancelled":
            raise PaymentsProtocolError("操作已被取消")
        if wipeout_state["status"] == "lost":
            refreshed = _find_frame(page, "/wipeout?", timeout=3.0, cancel_token=cancel_token)
            if refreshed:
                frame = refreshed
                wipeout_state = _wait_wipeout_state(frame, timeout=10.0, cancel_token=cancel_token)
                if wipeout_state["status"] == "cancelled":
                    raise PaymentsProtocolError("操作已被取消")

        if wipeout_state["status"] == "lost":
            raise PaymentsProtocolError("关闭 profile 的 wipeout iframe 已失效，请重试")

        if wipeout_state["status"] == "blocked":
            has_google_ads = bool(wipeout_state.get("has_google_ads"))
            services = list(wipeout_state.get("services") or [])
            non_ads_services = list(wipeout_state.get("non_ads_services") or [])
            if not has_google_ads:
                if services:
                    detail = ", ".join(services)
                    raise PaymentsProtocolError(
                        f"关闭旧 Payments profile 被以下有效订阅/服务拦截（暂不支持自动关闭）：{detail}"
                    )
                snippet = re.sub(r"\s+", " ", str(wipeout_state.get("text") or "")).strip()[:160]
                raise PaymentsProtocolError(
                    f"关闭旧 Payments profile 被有效订阅或未决问题拦截：{snippet or '请打开远程桌面 (noVNC) 检查'}"
                )
            if non_ads_services:
                raise PaymentsProtocolError(
                    "关闭旧 Payments profile 除 Google Ads 外还被以下有效订阅/服务拦截："
                    f"{', '.join(non_ads_services)}"
                )

            if not ads_cancel_attempted:
                ads_cancel_attempted = True
                if tracker:
                    tracker.step("检测到有效 Google Ads 订阅，前往撤销", "info")
                ads_result = _cancel_google_ads_accounts(
                    page,
                    password,
                    totp_secret,
                    authuser=authuser,
                    cancel_token=cancel_token,
                )
                if tracker:
                    if ads_result.get("canceled", 0) > 0:
                        tracker.step(
                            "Google Ads 账号已撤销",
                            "ok",
                            f"已撤销 {ads_result['canceled']} 个账号，返回关闭旧 profile",
                        )
                    else:
                        tracker.step("Google Ads 账号已是撤销状态", "skip", "返回重试关闭旧 profile")
                if not _sleep_cancellable(4.0, cancel_token):
                    raise PaymentsProtocolError("操作已被取消")
                continue

            if attempt < max_attempts - 1:
                wait_seconds = 5.0 * attempt
                if tracker:
                    tracker.step(
                        "等待 Google Ads 撤销状态同步",
                        "info",
                        f"{int(wait_seconds)} 秒后重试关闭旧 profile",
                    )
                if not _sleep_cancellable(wait_seconds, cancel_token):
                    raise PaymentsProtocolError("操作已被取消")
                continue

            raise PaymentsProtocolError(
                "已撤销 Google Ads 账号，但 Google Payments 仍提示存在有效 Google Ads 订阅，"
                "请稍后重试或打开远程桌面 (noVNC) 检查"
            )

        cached_referer = _safe_frame_url(frame)
        cached_html = _safe_frame_html(frame)
        _choose_wipeout_reason(frame)
        cached_referer = _safe_frame_url(frame) or cached_referer
        cached_html = _safe_frame_html(frame) or cached_html
        captured = _wait_capture(
            frame,
            WIPEOUT_SUBMIT_URL_PATTERN,
            timeout=15,
            trigger=lambda: (
                _click_text(frame, "Close payments profile")
                or _click_primary_action_button(frame)
            ),
            cancel_token=cancel_token,
        )
        if cancel_token is not None and cancel_token.is_cancelled:
            raise PaymentsProtocolError("操作已被取消")
        referer = _safe_frame_url(frame) or cached_referer
        with _payments_api(page) as api:
            if captured:
                response = api.replay(captured, referer=referer)
            else:
                frame_html = _safe_frame_html(frame) or cached_html
                if not referer:
                    raise PaymentsProtocolError("关闭 profile 的 wipeout 页面已失效，无法构建提交请求")
                state = parse_payments_frame_state(frame_html)
                fields = build_close_payload(state)
                captured = CapturedRequest(
                    url=build_wipeout_submit_url(referer),
                    body=urlencode(fields),
                )
                response = api.replay(captured, referer=referer)
        authuser = extract_authuser(str(response.url)) or authuser
        return authuser, response.status_code

    raise PaymentsProtocolError("多次重试后仍无法关闭旧 Payments profile")


def _is_billing_address_expanded(frame) -> bool:
    try:
        return bool(
            frame.run_js(
                """
                return (function() {
                  var container = document.querySelector('.b3id-collapsable-container');
                  if (container && container.classList.contains('collapsed')) return false;
                  var n = document.querySelector('input[name="ADDRESS_LINE_1"]');
                  if (!n || !n.getClientRects().length) return false;
                  var r = n.getBoundingClientRect();
                  var cs = window.getComputedStyle ? getComputedStyle(n) : null;
                  if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
                  return r.width > 0 && r.height > 0;
                })()
                """
            )
        )
    except Exception:
        return False


def _is_country_selector_visible(frame) -> bool:
    try:
        return bool(
            frame.run_js(
                """
                return (function() {
                  var container = document.querySelector('.b3id-collapsable-container');
                  if (container && container.classList.contains('collapsed')) return false;
                  var n = document.querySelector('.countryselector-select');
                  if (!n || !n.getClientRects().length) return false;
                  var r = n.getBoundingClientRect();
                  var cs = window.getComputedStyle ? getComputedStyle(n) : null;
                  if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
                  return r.width > 0 && r.height > 0;
                })()
                """
            )
        )
    except Exception:
        return False


def _is_address_select_visible(frame, data_name: str) -> bool:
    if not hasattr(frame, "run_js"):
        return True
    try:
        return bool(
            frame.run_js(
                """
                return (function(name) {
                  var container = document.querySelector('.b3id-collapsable-container');
                  if (container && container.classList.contains('collapsed')) return false;
                  var el = document.querySelector(
                    '[data-name="' + name + '"].jfk-select, ' +
                    '[data-name="' + name + '"] .jfk-select, ' +
                    '[data-name="' + name + '"] [role="combobox"]'
                  );
                  if (!el || !el.getClientRects().length) return false;
                  var r = el.getBoundingClientRect();
                  var cs = window.getComputedStyle ? getComputedStyle(el) : null;
                  if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
                  return r.width > 0 && r.height > 0;
                })(__NAME__)
                """.replace("__NAME__", json.dumps(data_name))
            )
        )
    except Exception:
        return False


def _click_billing_address_trigger(frame) -> bool:
    """优先使用真实鼠标点击展开 Google Closure 折叠账单地址区域。"""
    trigger_selectors = (
        "css:.b3-collapsing-form-collapsed-content",
        "css:.b3-collapsing-form-placeholder-text",
        "css:.b3-collapsing-form-edit-icon",
        "css:.b3id-credit-card-billing-address-collapsing-form",
    )
    if hasattr(frame, "ele"):
        for selector in trigger_selectors:
            try:
                trigger = frame.ele(selector, timeout=1.5)
            except Exception:
                trigger = None
            if not trigger:
                continue
            try:
                trigger.click()
                return True
            except Exception:
                continue

    try:
        return bool(
            frame.run_js(
                """
                return (function() {
                  var selectors = [
                    '.b3-collapsing-form-collapsed-content',
                    '.b3-collapsing-form-placeholder-text',
                    '.b3-collapsing-form-edit-icon',
                    '.b3id-credit-card-billing-address-collapsing-form'
                  ];
                  for (var s = 0; s < selectors.length; s++) {
                    var el = document.querySelector(selectors[s]);
                    var r = el ? el.getBoundingClientRect() : null;
                    if (el && el.getClientRects().length && r && r.width > 0 && r.height > 0) {
                      el.scrollIntoView && el.scrollIntoView({block: 'center'});
                      el.focus && el.focus();
                      el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                      el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                      el.click();
                      return true;
                    }
                  }
                  var nodes = document.querySelectorAll('*');
                  for (var i = 0; i < nodes.length; i++) {
                    var node = nodes[i];
                    var text = (node.textContent || '').replace(/\\s+/g, ' ').trim();
                    if (text === 'Billing address' && node.getClientRects().length) {
                      node.click();
                      return true;
                    }
                  }
                  return false;
                })()
                """
            )
        )
    except Exception:
        # 点击重建 iframe 时 run_js 可能丢失上下文，随后重新获取 frame。
        return False


def _expand_billing_address(page, frame, *, require_address_fields: bool = False):
    """展开账单地址并验证真正展开；切换国家后 Google 会收起并重建该区域。"""
    def _is_ready(target_frame) -> bool:
        if _is_billing_address_expanded(target_frame):
            return True
        return (not require_address_fields) and _is_country_selector_visible(target_frame)

    if _is_ready(frame):
        return frame

    for _ in range(4):
        refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=5)
        if refreshed:
            frame = refreshed
        if _is_ready(frame):
            return frame
        _click_billing_address_trigger(frame)
        wait_until = time.monotonic() + 3.0
        while time.monotonic() < wait_until:
            time.sleep(0.3)
            refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=3)
            if refreshed:
                frame = refreshed
            if _is_ready(frame):
                return frame

    raise PaymentsProtocolError("账单地址区域未能展开，请确认页面未停留在折叠状态")


def _menu_option_code_hint(label: str) -> str:
    cleaned = re.sub(r"\s+", " ", label or "").strip()
    match = re.search(r"\(([A-Za-z]{2})\)\s*$", cleaned)
    if match:
        return match.group(1).casefold()
    return _US_STATE_CODES.get(cleaned.casefold(), "").casefold()


def _is_us_selection(value: str, caption: str) -> bool:
    """判断当前账单国家下拉框是否已选中美国（兼容任意界面语言）。"""
    code = (value or "").strip().upper()
    if code != "US":
        return False
    folded = (caption or "").strip().casefold()
    if not folded:
        return True
    code_in_caption = re.search(r"\(([a-z]{2})\)", folded)
    if code_in_caption:
        return code_in_caption.group(1) == "us"
    return True


def _select_visible_menu_option(page, frame, label: str) -> bool:
    """用真实鼠标点击可见菜单项，支持国家与州下拉框（自动滚动到可视区）。"""
    target = re.sub(r"\s+", " ", label).strip().casefold()
    code_hint = _menu_option_code_hint(label)
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=2)
        if refreshed:
            frame = refreshed

        if hasattr(frame, "run_js") and hasattr(frame, "ele"):
            try:
                marked = frame.run_js(
                    """
                    return (function(target, codeHint) {
                      var items = document.querySelectorAll('[role="menuitem"], .goog-menuitem');
                      for (var i = 0; i < items.length; i++) {
                        items[i].removeAttribute('data-accops-menu-target');
                      }
                      var exactMatch = null;
                      var dataMatch = null;
                      var codeMatch = null;
                      for (var j = 0; j < items.length; j++) {
                        var el = items[j];
                        if (!el.getClientRects().length) continue;
                        var r = el.getBoundingClientRect();
                        if (!r || r.width <= 0 || r.height <= 0) continue;
                        var text = (el.textContent || '').replace(/\\s+/g, ' ').trim().toLowerCase();
                        if (text === target) {
                          exactMatch = el;
                          break;
                        }
                        if (codeHint) {
                          var dv = (el.getAttribute('data-value') || '').trim().toLowerCase();
                          var dc = (el.getAttribute('data-country-code') || '').trim().toLowerCase();
                          if (!dataMatch && (dv === codeHint || dc === codeHint)) {
                            dataMatch = el;
                          }
                          if (!codeMatch && text.indexOf('(' + codeHint + ')') !== -1) {
                            codeMatch = el;
                          }
                        }
                      }
                      var chosen = exactMatch || dataMatch || codeMatch;
                      if (chosen) {
                        chosen.scrollIntoView && chosen.scrollIntoView({block: 'center', inline: 'nearest'});
                        chosen.setAttribute('data-accops-menu-target', '1');
                        return true;
                      }
                      return false;
                    })(__TARGET__, __CODE_HINT__)
                    """.replace("__TARGET__", json.dumps(target)).replace(
                        "__CODE_HINT__", json.dumps(code_hint)
                    )
                )
            except Exception:
                marked = False
            if marked:
                try:
                    option = frame.ele('css:[data-accops-menu-target="1"]', timeout=1.5)
                except Exception:
                    option = None
                if option:
                    try:
                        option.click()
                        return True
                    except Exception:
                        pass

        try:
            options = frame.eles("css:[role='menuitem'], .goog-menuitem")
        except Exception:
            options = []
        exact_option = None
        data_option = None
        code_option = None
        for option in options:
            try:
                text = re.sub(r"\s+", " ", option.text or "").strip().casefold()
            except Exception:
                continue
            if text == target:
                exact_option = option
                break
            if code_hint:
                data_val = ""
                try:
                    if hasattr(option, "attr"):
                        data_val = str(option.attr("data-value") or "").strip().casefold()
                except Exception:
                    data_val = ""
                if data_option is None and data_val == code_hint:
                    data_option = option
                if code_option is None and f"({code_hint})" in text:
                    code_option = option
        for candidate in (exact_option, data_option, code_option):
            if candidate is None:
                continue
            try:
                candidate.click()
                return True
            except Exception:
                continue
        time.sleep(0.35)
    return False


def _country_selection(frame) -> tuple[str, str]:
    try:
        value = frame.run_js(
            """
            return {
              caption: (document.querySelector('.countryselector-select')?.textContent || '').trim(),
              value: (document.querySelector('input[name="COUNTRY"]')?.value || '').trim()
            }
            """
        )
    except Exception:
        return "", ""
    if not isinstance(value, dict):
        return "", ""
    return str(value.get("value") or "").upper(), str(value.get("caption") or "")


def _plant_frame_marker(frame, token: str) -> bool:
    """在当前 iframe window 写入标记，用于检测切换国家后 Google 是否重载了整个 iframe。"""
    if not hasattr(frame, "run_js"):
        return False
    try:
        res = frame.run_js(
            "window.__accopsCountrySwitchToken = __TOKEN__;"
            "return window.__accopsCountrySwitchToken === __TOKEN__;".replace(
                "__TOKEN__", json.dumps(token)
            )
        )
        return res is True
    except Exception:
        return False


def _read_frame_reload_state(frame, token: str) -> tuple[bool, bool]:
    """返回 (iframe 已重载清除旧标记, document.readyState === 'complete')。"""
    if not hasattr(frame, "run_js"):
        return True, True
    try:
        res = frame.run_js(
            "return {"
            "cleared: window.__accopsCountrySwitchToken !== __TOKEN__,"
            "ready: document.readyState === 'complete'"
            "};".replace("__TOKEN__", json.dumps(token))
        )
    except Exception:
        return False, False
    if not isinstance(res, dict):
        return False, False
    return bool(res.get("cleared")), bool(res.get("ready"))


def _ensure_us_country(page, frame):
    """打开国家下拉框并明确选择 United States (US)，并等待切换触发的 iframe 重载完成。"""
    value, caption = _country_selection(frame)
    if _is_us_selection(value, caption):
        return frame

    switch_token = f"us-{time.monotonic_ns()}"
    marker_planted = False
    selected = False
    for attempt in range(3):
        refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=3)
        if refreshed:
            frame = refreshed
        if not _is_country_selector_visible(frame):
            frame = _expand_billing_address(page, frame, require_address_fields=False)
        marker_planted = _plant_frame_marker(frame, switch_token)
        selector = frame.ele("css:.countryselector-select", timeout=5)
        if not selector:
            if attempt < 2:
                frame = _expand_billing_address(page, frame, require_address_fields=False)
                continue
            raise PaymentsProtocolError("账单地址未找到国家下拉框")
        if hasattr(frame, "run_js"):
            try:
                frame.run_js(
                    "var el = document.querySelector('.countryselector-select');"
                    "if (el && el.scrollIntoView) el.scrollIntoView({block: 'center'});"
                )
            except Exception:
                pass
        try:
            selector.click()
        except Exception:
            if attempt < 2:
                time.sleep(0.4)
                frame = _expand_billing_address(page, frame, require_address_fields=False)
                continue
            raise PaymentsProtocolError("账单国家下拉框不可点击（账单地址可能处于折叠状态）") from None
        time.sleep(0.5)
        if _select_visible_menu_option(page, frame, "United States (US)"):
            selected = True
            break
    if not selected:
        raise PaymentsProtocolError("国家下拉框中未找到 United States (US)")

    # 切换国家后 Google 会先在旧 iframe 内临时显示 US，约 3~4 秒后再重载整个
    # /embedded/instrument_manager iframe 并重新折叠账单地址；必须等重载落地再填表。
    deadline = time.monotonic() + 18.0
    us_seen_at: float | None = None
    reload_grace_seconds = 7.5
    while time.monotonic() < deadline:
        refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=2)
        if refreshed:
            frame = refreshed
        value, caption = _country_selection(frame)
        is_us = _is_us_selection(value, caption)
        if is_us:
            if us_seen_at is None:
                us_seen_at = time.monotonic()
            if not marker_planted:
                return frame
            cleared, ready = _read_frame_reload_state(frame, switch_token)
            if cleared and ready:
                time.sleep(0.5)
                return _find_frame(page, "/embedded/instrument_manager", timeout=3) or frame
            if time.monotonic() - us_seen_at >= reload_grace_seconds:
                return frame
        time.sleep(0.35)
    raise PaymentsProtocolError("账单国家没有成功切换为 United States (US)")


def _select_address_option(page, frame, data_name: str, value: str, label: str):
    target_lower = re.sub(r"\s+", " ", label).strip().casefold()
    for attempt in range(4):
        refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=3)
        if refreshed:
            frame = refreshed
        if not _is_address_select_visible(frame, data_name):
            frame = _expand_billing_address(page, frame, require_address_fields=True)
        selector = (
            frame.ele(f'css:[data-name="{data_name}"].jfk-select', timeout=3)
            or frame.ele(f'css:[data-name="{data_name}"] .jfk-select', timeout=3)
            or frame.ele(f'css:[data-name="{data_name}"] [role="combobox"]', timeout=2)
        )
        if not selector:
            if attempt < 3:
                frame = _expand_billing_address(page, frame, require_address_fields=True)
                time.sleep(0.4)
                continue
            raise PaymentsProtocolError(f"账单地址未找到 {data_name} 下拉框")
        if hasattr(frame, "run_js"):
            try:
                frame.run_js(
                    """
                    var el = document.querySelector(
                      '[data-name="__NAME__"].jfk-select, ' +
                      '[data-name="__NAME__"] .jfk-select, ' +
                      '[data-name="__NAME__"] [role="combobox"]'
                    );
                    if (el && el.scrollIntoView) el.scrollIntoView({block: 'center'});
                    """.replace("__NAME__", data_name)
                )
            except Exception:
                pass
        try:
            selector.click()
        except Exception:
            if attempt < 3:
                time.sleep(0.4)
                frame = _expand_billing_address(page, frame, require_address_fields=True)
                continue
            raise PaymentsProtocolError(
                f"账单地址 {data_name} 下拉框不可点击（账单地址可能处于折叠状态）"
            ) from None
        time.sleep(0.4)
        if not _select_visible_menu_option(page, frame, label):
            if attempt < 3:
                continue
            raise PaymentsProtocolError(f"下拉框中未找到 {label} ({value})")
        time.sleep(0.5)
        frame = _find_frame(page, "/embedded/instrument_manager", timeout=5) or frame
        if not hasattr(frame, "run_js"):
            return frame
        try:
            caption = frame.run_js(
                """
                var el = document.querySelector(
                  '[data-name="__NAME__"].jfk-select, ' +
                  '[data-name="__NAME__"] .jfk-select, ' +
                  '[data-name="__NAME__"] [role="combobox"]'
                );
                return (el ? el.textContent : '').replace(/\\s+/g, ' ').trim();
                """.replace("__NAME__", data_name)
            )
        except Exception:
            return frame
        value_lower = (value or "").strip().casefold()
        caption_lower = caption.casefold() if isinstance(caption, str) else ""
        if (
            not isinstance(caption, str)
            or caption_lower == target_lower
            or target_lower in caption_lower
            or (value_lower and (caption_lower == value_lower or f"({value_lower})" in caption_lower))
        ):
            return frame
        if value_lower:
            try:
                selected_val = frame.run_js(
                    "return (document.querySelector('input[name=\"__NAME__\"]')?.value || '').trim();"
                    .replace("__NAME__", data_name)
                )
                if isinstance(selected_val, str) and selected_val.strip().casefold() == value_lower:
                    return frame
            except Exception:
                pass
    raise PaymentsProtocolError(f"下拉框未能选中 {label} ({value})")


def _fill_inputs_js(frame, values: dict[str, str]) -> dict[str, bool]:
    js = r"""
    return (function(values) {
      var report = {};
      function pickInput(name) {
        var all = document.querySelectorAll('input[name="' + name + '"]');
        for (var i = 0; i < all.length; i++) {
          var el = all[i];
          if (el.disabled) continue;
          if (!el.getClientRects || !el.getClientRects().length) continue;
          var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
          var cs = window.getComputedStyle ? getComputedStyle(el) : null;
          if (r.width > 0 && r.height > 0 && (!cs || (cs.display !== 'none' && cs.visibility !== 'hidden'))) {
            return el;
          }
        }
        return all.length ? all[0] : null;
      }
      function setNative(input, value) {
        if (!input) return false;
        input.scrollIntoView && input.scrollIntoView({block: 'center'});
        input.focus && input.focus();
        var proto = Object.getPrototypeOf(input);
        var descriptor = Object.getOwnPropertyDescriptor(proto, 'value');
        if (descriptor && descriptor.set) descriptor.set.call(input, value);
        else input.value = value;
        var lastChar = value ? String(value).charAt(String(value).length - 1) : '';
        input.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: lastChar}));
        input.dispatchEvent(new Event('input', {bubbles: true}));
        input.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: lastChar}));
        input.dispatchEvent(new Event('change', {bubbles: true}));
        input.blur && input.blur();
        return true;
      }
      Object.keys(values).forEach(function(name) {
        var input = pickInput(name);
        report[name] = setNative(input, values[name]);
      });
      return report;
    })(__ACC_OPS_VALUES__)
    """.replace("__ACC_OPS_VALUES__", json.dumps(values))
    report = frame.run_js(js)
    return report if isinstance(report, dict) else {}


def _dismiss_autocomplete_overlay(frame) -> None:
    """安全失焦地址输入框以收起地址联想浮层。

    绝对不能派发 Escape 键事件：Google Payments 的 Add credit or debit card
    弹窗监听 Escape 关闭整个对话框并销毁 instrument_manager iframe。
    """
    if not hasattr(frame, "run_js"):
        return
    try:
        frame.run_js(
            """
            return (function() {
              var el = document.querySelector('input[name="ADDRESS_LINE_1"]');
              if (el && el.blur) el.blur();
              var active = document.activeElement;
              if (active && active !== document.body && active.blur) {
                active.blur();
              }
              return true;
            })()
            """
        )
    except Exception:
        pass


def _fill_combined_expiry_if_present(frame, month: int, year: int) -> bool:
    """若页面使用单框 MM/YY 有效期输入（无独立 ccmonth/ccyear），自动兼容填写。"""
    if not hasattr(frame, "run_js"):
        return False
    formatted = f"{month:02d}/{year % 100:02d}"
    js = r"""
    return (function(value) {
      var candidates = document.querySelectorAll(
        'input[autocomplete="cc-exp"], input[name*="exp" i], input[aria-label*="MM" i], input[placeholder*="MM" i]'
      );
      for (var i = 0; i < candidates.length; i++) {
        var input = candidates[i];
        if (input.disabled || !input.getClientRects || !input.getClientRects().length) continue;
        var r = input.getBoundingClientRect ? input.getBoundingClientRect() : {width: 1, height: 1};
        if (r.width <= 0 || r.height <= 0) continue;
        input.scrollIntoView && input.scrollIntoView({block: 'center'});
        input.focus && input.focus();
        var proto = Object.getPrototypeOf(input);
        var descriptor = Object.getOwnPropertyDescriptor(proto, 'value');
        if (descriptor && descriptor.set) descriptor.set.call(input, value);
        else input.value = value;
        input.dispatchEvent(new KeyboardEvent('keydown', {bubbles: true, key: value.slice(-1)}));
        input.dispatchEvent(new Event('input', {bubbles: true}));
        input.dispatchEvent(new KeyboardEvent('keyup', {bubbles: true, key: value.slice(-1)}));
        input.dispatchEvent(new Event('change', {bubbles: true}));
        input.blur && input.blur();
        return true;
      }
      return false;
    })(__VAL__)
    """.replace("__VAL__", json.dumps(formatted))
    try:
        return bool(frame.run_js(js))
    except Exception:
        return False


def _find_invalid_or_empty_inputs(frame, expected_values: dict[str, str]) -> list[str]:
    """检查必填输入框是否仍为空/值未生效，或被 Google Closure 标记为非法。"""
    if not hasattr(frame, "run_js"):
        return []
    js = r"""
    return (function(expected) {
      function pickInput(name) {
        var all = document.querySelectorAll('input[name="' + name + '"]');
        for (var i = 0; i < all.length; i++) {
          var el = all[i];
          if (el.disabled) continue;
          if (!el.getClientRects || !el.getClientRects().length) continue;
          var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
          var cs = window.getComputedStyle ? getComputedStyle(el) : null;
          if (r.width > 0 && r.height > 0 && (!cs || (cs.display !== 'none' && cs.visibility !== 'hidden'))) {
            return el;
          }
        }
        return all.length ? all[0] : null;
      }
      function isInvalid(input) {
        if (input.getAttribute('aria-invalid') === 'true') return true;
        if (input.classList && (input.classList.contains('b3-invalid-control') || input.classList.contains('b3-input-invalid'))) {
          return true;
        }
        var cur = input.parentElement;
        for (var depth = 0; depth < 4 && cur; depth++) {
          if (cur.getAttribute && cur.getAttribute('aria-invalid') === 'true') return true;
          if (cur.classList && (
            cur.classList.contains('b3-invalid-control') ||
            cur.classList.contains('b3-input-invalid') ||
            cur.classList.contains('b3-field-invalid') ||
            (
              cur.classList.contains('invalid') &&
              (cur.classList.contains('b3-input') || cur.classList.contains('b3id-input'))
            )
          )) {
            return true;
          }
          cur = cur.parentElement;
        }
        return false;
      }
      var bad = [];
      Object.keys(expected).forEach(function(name) {
        var exp = String(expected[name] || '').trim();
        if (!exp) return;
        var input = pickInput(name);
        if (!input) return;
        var curVal = String(input.value || '').trim();
        var valueMismatch = false;
        if (name === 'cardnumber' || name === 'ccmonth' || name === 'ccyear' || name === 'cvc') {
          valueMismatch = curVal.replace(/\D/g, '') !== exp.replace(/\D/g, '');
        } else {
          valueMismatch = !curVal;
        }
        if (valueMismatch || isInvalid(input)) {
          bad.push(name);
        }
      });
      return bad;
    })(__EXPECTED__)
    """.replace("__EXPECTED__", json.dumps(expected_values))
    try:
        res = frame.run_js(js)
    except Exception:
        return []
    return [str(name) for name in res] if isinstance(res, list) else []


def _repair_invalid_inputs(frame, expected_values: dict[str, str]) -> list[str]:
    """对 JS 填值后未通过 Google Closure 校验的输入框，改用真实键盘输入修复。"""
    if not (hasattr(frame, "run_js") and hasattr(frame, "ele")):
        return []
    bad_names = _find_invalid_or_empty_inputs(frame, expected_values)
    if not bad_names:
        return []
    logger.info("[payments] 检测到未通过校验的表单字段，使用真实键盘输入修复: %s", bad_names)
    repaired: list[str] = []
    address_field_names = {"ADDRESS_LINE_1", "ADDRESS_LINE_2", "LOCALITY", "POSTAL_CODE"}
    if any(name in address_field_names for name in bad_names) and not _is_billing_address_expanded(frame):
        _click_billing_address_trigger(frame)
        time.sleep(0.5)

    for name in bad_names:
        val = str(expected_values.get(name) or "")
        if not val:
            continue
        marked = False
        try:
            marked = bool(
                frame.run_js(
                    """
                    return (function(name) {
                      var prev = document.querySelectorAll('[data-accops-input-target="1"]');
                      for (var k = 0; k < prev.length; k++) prev[k].removeAttribute('data-accops-input-target');
                      var all = document.querySelectorAll('input[name="' + name + '"]');
                      var chosen = null;
                      for (var i = 0; i < all.length; i++) {
                        var el = all[i];
                        if (el.disabled || !el.getClientRects || !el.getClientRects().length) continue;
                        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
                        if (r.width > 0 && r.height > 0) { chosen = el; break; }
                      }
                      if (!chosen && all.length) chosen = all[0];
                      if (!chosen) return false;
                      chosen.scrollIntoView && chosen.scrollIntoView({block: 'center', inline: 'nearest'});
                      chosen.setAttribute('data-accops-input-target', '1');
                      return true;
                    })(__NAME__)
                    """.replace("__NAME__", json.dumps(name))
                )
            )
        except Exception:
            marked = False
        if not marked:
            continue
        try:
            el = frame.ele('css:[data-accops-input-target="1"]', timeout=1.5)
            if el:
                el.click()
                el.input(val, clear=True)
                frame.run_js(
                    """
                    return (function() {
                      var n = document.querySelector('[data-accops-input-target="1"]');
                      if (n) {
                        n.dispatchEvent(new Event('change', {bubbles: true}));
                        n.blur && n.blur();
                      }
                      return true;
                    })()
                    """
                )
                repaired.append(name)
                time.sleep(0.25)
        except Exception as exc:
            logger.debug("[payments] 真实输入修复字段 %s 失败: %s", name, exc)
    if repaired:
        _dismiss_autocomplete_overlay(frame)
        time.sleep(0.35)
    return repaired


def _collect_form_errors(frame) -> list[str]:
    """采集 instrument_manager 表单中当前可见的校验错误提示。"""
    if not hasattr(frame, "run_js"):
        return []
    js = r"""
    return (function() {
      var messages = [];
      var seen = {};
      var nodes = document.querySelectorAll(
        '.b3-input-error, .b3id-input-error, .b3-error, ' +
        '.b3-input-error-msg, .b3-error-msg, .b3-form-error, .b3id-error-msg, [role="alert"]'
      );
      for (var i = 0; i < nodes.length; i++) {
        var el = nodes[i];
        if (!el.getClientRects || !el.getClientRects().length) continue;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
        if (r.width <= 0 || r.height <= 0) continue;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) continue;
        var text = (el.textContent || '').replace(/\s+/g, ' ').trim();
        if (text && !seen[text]) {
          seen[text] = true;
          messages.push(text.slice(0, 180));
        }
      }
      if (!messages.length) {
        var invalids = document.querySelectorAll(
          'input[aria-invalid="true"], .b3-invalid-control input, ' +
          '.b3-input.invalid input, .b3id-input.invalid input'
        );
        for (var j = 0; j < invalids.length; j++) {
          var inp = invalids[j];
          if (!inp.getClientRects || !inp.getClientRects().length) continue;
          var label = inp.getAttribute('aria-label') || inp.name || inp.placeholder || '';
          if (label && !seen[label]) {
            seen[label] = true;
            messages.push(label + ' 校验未通过');
          }
        }
      }
      return messages;
    })()
    """
    try:
        res = frame.run_js(js)
    except Exception:
        return []
    return [str(item) for item in res if item] if isinstance(res, list) else []


def _click_save_button(frame) -> tuple[str, str]:
    """滚动并点击 instrument_manager 的 Save 按钮。

    优先使用真实鼠标点击（DrissionPage ``ele.click()``），确保 Google Closure
    ``jfk-button``（``div[role="button"]``）收到完整的 mousedown/mouseup 触发提交。
    返回 ``(status, button_text)``，status 为 ``clicked`` / ``disabled`` / ``not_found``。
    """
    use_real_click = hasattr(frame, "ele")
    locate_js = r"""
    return (function(markOnly) {
      var prev = document.querySelectorAll('[data-accops-save-target="1"]');
      for (var k = 0; k < prev.length; k++) prev[k].removeAttribute('data-accops-save-target');

      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        var r = el.getBoundingClientRect ? el.getBoundingClientRect() : {width: 1, height: 1};
        if (r.width <= 0 || r.height <= 0) return false;
        var cs = window.getComputedStyle ? getComputedStyle(el) : null;
        if (cs && (cs.display === 'none' || cs.visibility === 'hidden')) return false;
        return true;
      }

      function isDisabled(el) {
        return !!(
          el.disabled ||
          el.getAttribute('aria-disabled') === 'true' ||
          (el.classList && (
            el.classList.contains('jfk-button-disabled') ||
            el.classList.contains('b3-button-disabled')
          ))
        );
      }

      var target = null;
      var primary = document.querySelectorAll(
        '.b3id-instrument-manager-submit-button, [data-id="submit-button"], ' +
        '.submit-button.b3-primary-button'
      );
      for (var i = 0; i < primary.length; i++) {
        if (isVisible(primary[i])) {
          target = primary[i];
          break;
        }
      }
      if (!target) {
        var nodes = document.querySelectorAll('button, [role="button"], .jfk-button, div[data-button-type="2"]');
        for (var j = 0; j < nodes.length; j++) {
          var node = nodes[j];
          if (!isVisible(node)) continue;
          var txt = (node.textContent || '').replace(/\s+/g, ' ').trim().toLowerCase();
          if (
            txt === 'save' ||
            txt === '保存' ||
            txt === 'lưu' ||
            txt === '保存する' ||
            txt === '저장' ||
            txt === 'enregistrer' ||
            txt === 'speichern' ||
            txt === 'guardar' ||
            txt === 'salva' ||
            txt === 'salvar' ||
            txt === 'сохранить'
          ) {
            target = node;
            break;
          }
        }
      }
      if (!target) {
        var fallbackPrimary = document.querySelectorAll(
          '.b3-primary-button, .jfk-button-action, button[type="submit"]'
        );
        for (var m = 0; m < fallbackPrimary.length; m++) {
          if (isVisible(fallbackPrimary[m])) {
            target = fallbackPrimary[m];
            break;
          }
        }
      }
      if (!target) return {status: 'not_found', text: ''};
      var label = (target.textContent || '').replace(/\s+/g, ' ').trim();
      if (isDisabled(target)) return {status: 'disabled', text: label};
      if (target.scrollIntoView) {
        target.scrollIntoView({block: 'center', inline: 'nearest'});
      }
      if (markOnly) {
        target.setAttribute('data-accops-save-target', '1');
        return {status: 'ready', text: label};
      }
      target.focus && target.focus();
      target.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
      target.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
      target.click();
      return {status: 'clicked', text: label};
    })(__MARK_ONLY__)
    """.replace("__MARK_ONLY__", "true" if use_real_click else "false")

    try:
        info = frame.run_js(locate_js)
    except Exception:
        return "not_found", ""
    if not isinstance(info, dict):
        return "not_found", ""
    status = str(info.get("status") or "not_found")
    label = str(info.get("text") or "")
    if status in ("not_found", "disabled", "clicked"):
        return status, label

    # 优先使用 DrissionPage 真实点击；若失败再回退到完整 JS 鼠标事件序列。
    try:
        btn = frame.ele('css:[data-accops-save-target="1"]', timeout=1.5)
    except Exception:
        btn = None
    if btn:
        try:
            btn.click()
            return "clicked", label
        except Exception as exc:
            logger.debug("[payments] 真实点击 Save 按钮失败，降级为鼠标事件序列: %s", exc)

    try:
        clicked = bool(
            frame.run_js(
                """
                return (function() {
                  var b = document.querySelector('[data-accops-save-target="1"]');
                  if (!b) return false;
                  b.scrollIntoView && b.scrollIntoView({block: 'center', inline: 'nearest'});
                  b.focus && b.focus();
                  b.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true}));
                  b.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true}));
                  b.click();
                  return true;
                })()
                """
            )
        )
    except Exception:
        clicked = False
    return ("clicked" if clicked else "not_found"), label


def _expected_form_values(config: dict[str, Any]) -> dict[str, str]:
    month = int(config.get("expiry_month"))
    year = int(config.get("expiry_year"))
    card_number = re.sub(r"[\s-]+", "", str(config.get("card_number") or ""))
    card_cvc = str(config.get("card_cvc") or "").strip()
    return {
        "ADDRESS_LINE_1": str(config.get("address_line1") or "").strip(),
        "ADDRESS_LINE_2": str(config.get("address_line2") or "").strip(),
        "LOCALITY": str(config.get("city") or "").strip(),
        "POSTAL_CODE": str(config.get("postal_code") or "").strip(),
        "cardnumber": card_number,
        "ccmonth": f"{month:02d}",
        "ccyear": f"{year % 100:02d}",
        "cvc": card_cvc,
        "ccname": str(config.get("cardholder_name") or "").strip(),
    }


def _parse_visible_save_decline(visible_text: str) -> SaveInstrumentResult | None:
    """仅在页面出现明确的 Google Payments 错误码或发卡行拒绝文案时解析结果。

    不能直接把整页 innerText 丢给 parse_save_response，否则页面标题里的
    "Add a payment method" 会误触发 payment_method_rejected。
    """
    text = re.sub(r"\s+", " ", visible_text or "").strip()
    if not text:
        return None
    lower = text.casefold()
    has_code = bool(re.search(r"\b(?:OR|GE|BV)-[A-Z0-9-]{3,}\b", text))
    has_decline = any(
        marker in lower
        for marker in (
            "issuer declined",
            "declined this request",
            "card was declined",
            "use a different payment method",
            "发卡行拒绝",
            "发卡机构拒绝",
            "từ chối",
            "nhà phát hành",
        )
    )
    if not (has_code or has_decline):
        return None
    return parse_save_response(text)


def _refresh_instrument_frame(page, frame, *, timeout: float = 3.0):
    if not (hasattr(page, "get_frames") or hasattr(page, "get_tabs")):
        return frame
    return _find_frame(page, "/embedded/instrument_manager", timeout=timeout) or frame


def _fill_inputs_with_refresh(page, frame, values: dict[str, str]):
    """填表并兼容 Google 偶发的局部 iframe 刷新（自动重取 iframe 重试一次）。"""
    try:
        return frame, _fill_inputs_js(frame, values)
    except Exception as exc:
        err_name = type(exc).__name__
        if err_name not in ("ElementLostError", "ContextLostError"):
            raise
        refreshed = _refresh_instrument_frame(page, frame, timeout=8.0)
        if refreshed is frame:
            raise
        logger.info("[payments] instrument_manager iframe 发生刷新，重新绑定后重试填表")
        return refreshed, _fill_inputs_js(refreshed, values)


def _fill_instrument_form(page, frame, config: dict[str, Any]):
    """按 Google Payments 真实交互顺序填表：
    1. 先展开「Billing address」并选择国家 United States (US)（选完国家才会显示美国地址表单）；
    2. 填写美国账单地址并选择州（State / ADMIN_AREA）；
    3. 最后再填写银行卡号、有效期、CVC 与持卡人姓名，避免切换国家/展开地址重置卡信息。
    """
    state_code = str(config.get("state") or "").upper()
    month = int(config.get("expiry_month"))
    year = int(config.get("expiry_year"))
    country = str(config.get("country") or "US").upper()
    if country != "US":
        raise PaymentsProtocolError("当前仅支持选择 United States (US)")

    # ① 展开账单地址区域 → 切换/确认国家为 United States (US) → 确认美国地址字段已展开可见
    frame = _expand_billing_address(page, frame, require_address_fields=False)
    frame = _ensure_us_country(page, frame)
    # 选择国家后 Google 可能会收起并重建美国地址表单，必须再次确保 ADDRESS_LINE_1 可见。
    time.sleep(0.6)
    frame = _expand_billing_address(page, frame, require_address_fields=True)

    # 先选州再填街道地址，避免 ADDRESS_LINE_1 的地址联想浮层遮挡 State 下拉框。
    frame = _select_address_option(
        page,
        frame,
        "ADMIN_AREA",
        state_code,
        _US_STATE_NAMES.get(state_code, state_code),
    )
    expected = _expected_form_values(config)
    address_values = {
        "ADDRESS_LINE_1": expected["ADDRESS_LINE_1"],
        "ADDRESS_LINE_2": expected["ADDRESS_LINE_2"],
        "LOCALITY": expected["LOCALITY"],
        "POSTAL_CODE": expected["POSTAL_CODE"],
    }
    frame, address_report = _fill_inputs_with_refresh(page, frame, address_values)
    _dismiss_autocomplete_overlay(frame)
    frame = _refresh_instrument_frame(page, frame, timeout=1.5)

    # ② 国家与美国账单地址全部就绪后，再填写银行卡信息
    card_values = {
        "cardnumber": expected["cardnumber"],
        "ccmonth": expected["ccmonth"],
        "ccyear": expected["ccyear"],
        "cvc": expected["cvc"],
        "ccname": expected["ccname"],
    }
    frame, card_report = _fill_inputs_with_refresh(page, frame, card_values)
    if not card_report.get("ccmonth") or not card_report.get("ccyear"):
        if _fill_combined_expiry_if_present(frame, month, year):
            card_report["ccmonth"] = True
            card_report["ccyear"] = True

    full_report = {**address_report, **card_report}
    required_fields = (
        "ADDRESS_LINE_1",
        "LOCALITY",
        "POSTAL_CODE",
        "cardnumber",
        "ccmonth",
        "ccyear",
        "cvc",
        "ccname",
    )
    missing_fields = [field for field in required_fields if full_report.get(field) is False]
    if missing_fields:
        raise PaymentsProtocolError(f"付款表单缺少必填输入框: {', '.join(missing_fields)}")

    time.sleep(0.4)
    _repair_invalid_inputs(frame, expected)

    value, caption = _country_selection(frame)
    if not _is_us_selection(value, caption):
        raise PaymentsProtocolError("提交前校验失败：账单国家不是 United States (US)")
    time.sleep(0.6)
    return frame, full_report


def _open_instrument_manager(
    page,
    authuser: str,
    password: str = "",
    totp_secret: str = "",
    cancel_token=None,
):
    current_url = safe_url(page).casefold()
    already_on_signup = "payments.google.com" in current_url and "/signup" in current_url
    if already_on_signup:
        authuser = extract_authuser(safe_url(page)) or authuser
        frame = _find_frame(page, "/embedded/instrument_manager", timeout=2, cancel_token=cancel_token)
        if frame:
            return frame, authuser
    else:
        authuser = _navigate_payments_wrapper(page, "home/signup", authuser, cancel_token)
        frame = _find_frame(page, "/embedded/instrument_manager", timeout=8, cancel_token=cancel_token)
        if frame:
            return frame, authuser

    for attempt in range(4):
        # 点击可能同步挂载 iframe，导致 run_js 在点击瞬间丢失执行上下文并
        # 返回 False；不能据此跳过等待，必须无条件检查 instrument_manager。
        (
            _click_on_any(page, "Add a payment method")
            or _click_on_any(page, "Add payment method")
            or _click_signup_primary_cta(page)
        )
        frame = _find_frame(
            page,
            "/embedded/instrument_manager",
            timeout=25,
            cancel_token=cancel_token,
        )
        if frame:
            return frame, authuser
        if attempt == 0 and already_on_signup:
            authuser = _navigate_payments_wrapper(page, "home/signup", authuser, cancel_token)
            already_on_signup = False
        _enter_auth_if_present(page, password, totp_secret)
        time.sleep(1.0)
    raise PaymentsProtocolError("美国 Payments signup 页面未加载 instrument_manager")


def _save_credit_card(
    page,
    config: dict[str, Any],
    *,
    authuser: str,
    password: str,
    totp_secret: str,
    cancel_token=None,
) -> tuple[SaveInstrumentResult, str, bool]:
    frame, authuser = _open_instrument_manager(
        page, authuser, password, totp_secret, cancel_token
    )
    frame, _ = _fill_instrument_form(page, frame, config)
    refreshed = _find_frame(page, "/embedded/instrument_manager", timeout=3)
    had_tracked_frame = refreshed is not None
    if refreshed:
        frame = refreshed
    cached_referer = _safe_frame_url(frame)
    expected = _expected_form_values(config)

    def _attempt_blocked_capture(target_frame) -> tuple[CapturedRequest | None, str, list[str]]:
        _activate_xhr_capture(target_frame, SAVE_INSTRUMENT_URL_PATTERN)
        status, _ = _click_save_button(target_frame)
        if status != "clicked":
            return None, status, _collect_form_errors(target_frame)
        started = time.monotonic()
        deadline = started + 15.0
        while time.monotonic() < deadline:
            if cancel_token is not None and cancel_token.is_cancelled:
                return None, "cancelled", []
            captured_req = _read_capture(target_frame)
            if captured_req:
                return captured_req, "captured", []
            if time.monotonic() - started >= 2.5:
                errs = _collect_form_errors(target_frame)
                if errs:
                    return None, "validation_error", errs
            time.sleep(0.25)
        return None, "timeout", _collect_form_errors(target_frame)

    captured, status, errors = _attempt_blocked_capture(frame)
    if status == "cancelled":
        raise PaymentsProtocolError("操作已被取消")
    if status == "not_found":
        raise PaymentsProtocolError("付款表单未找到 Save 按钮")

    # 若按钮禁用或点击后触发前端校验错误，使用真实键盘输入修复一次并重试提交。
    if captured is None and status in ("disabled", "validation_error"):
        repaired = _repair_invalid_inputs(frame, expected)
        if repaired:
            captured, status, errors = _attempt_blocked_capture(frame)
            if status == "cancelled":
                raise PaymentsProtocolError("操作已被取消")
        if captured is None:
            if errors:
                raise PaymentsProtocolError(f"付款表单校验未通过: {'; '.join(errors)}")
            if status == "disabled":
                raise PaymentsProtocolError("付款表单 Save 按钮处于禁用状态，请检查卡号/有效期/地址")

    referer = _safe_frame_url(frame) or cached_referer
    if captured:
        logger.info(
            "[payments] 捕获到保存请求: %s %s",
            captured.method,
            urlsplit(captured.url).path,
        )
        with _payments_api(page) as api:
            response = api.replay(captured, referer=referer)
        return parse_save_response(response.text), authuser, True

    # 检查页面是否已经直接显示发卡行拒绝等服务端错误码（未经过被拦截的 XHR）。
    parsed_visible = _parse_visible_save_decline(_visible_text(frame))
    if parsed_visible is not None:
        return parsed_visible, authuser, False

    # 解除拦截后再点击一次，观察浏览器原生提交结果（捕获到请求 / 弹窗关闭 / 服务端错误码）。
    _set_capture_block(frame, False)
    retry_status, _ = _click_save_button(frame)
    if retry_status == "disabled":
        errors = _collect_form_errors(frame)
        detail = f": {'; '.join(errors)}" if errors else ""
        raise PaymentsProtocolError(f"付款表单 Save 按钮处于禁用状态{detail}")

    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        if cancel_token is not None and cancel_token.is_cancelled:
            raise PaymentsProtocolError("操作已被取消")
        captured = _read_capture(frame)
        if captured:
            # 浏览器已放行真实请求，稍等响应渲染，优先识别发卡行拒绝等错误码。
            time.sleep(2.5)
            parsed_post = _parse_visible_save_decline(_visible_text(frame))
            if parsed_post is not None:
                return parsed_post, authuser, False
            return SaveInstrumentResult(
                accepted=True,
                payment_method_rejected=False,
                provider_error_code="",
                message="由浏览器页面提交，等待 Settings 最终校验",
            ), authuser, False
        if had_tracked_frame and _find_frame(page, "/embedded/instrument_manager", timeout=0.2) is None:
            return SaveInstrumentResult(
                accepted=True,
                payment_method_rejected=False,
                provider_error_code="",
                message="付款弹窗已提交并关闭，等待 Settings 最终校验",
            ), authuser, False
        parsed_live = _parse_visible_save_decline(_visible_text(frame))
        if parsed_live is not None:
            return parsed_live, authuser, False
        time.sleep(0.5)

    errors = _collect_form_errors(frame)
    seen = _read_seen_requests(frame)
    logger.warning(
        "[payments] 点击 Save 后未捕获到 %s (errors=%s, seen=%s)",
        SAVE_INSTRUMENT_URL_PATTERN,
        errors,
        seen,
    )
    if errors:
        raise PaymentsProtocolError(f"付款表单校验未通过: {'; '.join(errors)}")
    raise PaymentsProtocolError(
        "点击 Save 后未触发付款保存请求，请打开远程桌面 (noVNC) 检查表单或页面提示"
    )


def _address_visible(snapshot: PaymentsSettingsSnapshot, config: dict[str, Any]) -> bool:
    text = re.sub(r"\s+", " ", snapshot.raw_text or "").casefold()
    fields = (
        config.get("address_line1"),
        config.get("city"),
        config.get("postal_code"),
    )
    return all(str(value or "").strip().casefold() in text for value in fields if value)


def _record_result(account_id: int | None, result: AutomationResult, extra: dict) -> None:
    if account_id is None:
        return
    now = datetime.now(UTC)
    try:
        record_payment_profile_result(
            account_id,
            status="verified" if result.success else "failed",
            payments_profile_id=str(extra.get("payments_profile_id") or ""),
            payment_method_rejected=bool(extra.get("payment_method_rejected")),
            provider_error_code=str(extra.get("provider_error_code") or ""),
            verified_at=now if result.success else None,
        )
    except Exception as exc:
        logger.warning("[payments] 保存操作结果失败: %s", exc)

    observed_country = str(extra.get("country") or "").strip().upper()
    if not observed_country and result.success:
        observed_country = str(extra.get("target_country") or "").strip().upper()
    if observed_country:
        try:
            record_account_region(
                account_id,
                region_code=observed_country,
                region_source=REGION_SOURCE_VERIFIED,
                region_profile_id=str(extra.get("payments_profile_id") or ""),
                verified_at=now,
            )
        except Exception as exc:
            logger.warning("[payments] 同步账号地区失败: %s", exc)


def change_payments_country_sync(
    page,
    config: dict[str, Any],
    password: str,
    totp_secret: str = "",
    *,
    target_country: str = "US",
    account_id: int | None = None,
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """关闭旧 Payments profile，重建目标国家 profile，并验证最终 Settings。"""
    tracker = StepTracker("payments_country", on_step)
    target = str(target_country or "US").upper()

    required = (
        "cardholder_name",
        "address_line1",
        "city",
        "state",
        "postal_code",
        "card_number",
        "card_cvc",
        "expiry_month",
        "expiry_year",
    )
    if any(config.get(key) in (None, "") for key in required):
        return tracker.result(
            False,
            "付款配置不完整，请先在“改美区”中填写美国账单地址和银行卡",
            step="config",
        )

    extra: dict[str, Any] = {
        "target_country": target,
        "previous_country": "",
        "country": "",
        "payments_profile_id": "",
        "payment_method_rejected": False,
        "provider_error_code": "",
        "address": ", ".join(
            item
            for item in (
                config.get("address_line1"),
                config.get("address_line2"),
                config.get("city"),
                f"{config.get('state')} {config.get('postal_code')}",
                "United States",
            )
            if item
        ),
        "address_verified": False,
        "noop": False,
    }

    authuser = ""
    try:
        tracker.step("读取当前 Payments Settings", "info")
        snapshot, authuser = _settings_snapshot_for(
            page, password, totp_secret, authuser, cancel_token
        )
        extra["previous_country"] = snapshot.country_code
        if snapshot.country_code == target and snapshot.has_profile:
            extra.update(
                country=snapshot.country_code,
                payments_profile_id=snapshot.profile_id,
                address_verified=_address_visible(snapshot, config),
                noop=True,
            )
            result = tracker.result(
                True,
                f"当前已经是 {snapshot.country_name or target} ({target})，无需重复切换",
                step="already_target",
                extra=extra,
            )
            _record_result(account_id, result, extra)
            return result

        tracker.step(
            "检查当前地区",
            "ok",
            f"{snapshot.country_name or snapshot.country_code or '无 profile'}",
        )
        if snapshot.has_profile:
            if cancel_token is not None and cancel_token.is_cancelled:
                return tracker.result(False, "操作已被取消", step="cancelled", extra=extra)
            tracker.step("关闭旧 Payments profile", "info")
            authuser, _ = _close_old_profile(
                page,
                password,
                totp_secret,
                authuser=authuser,
                cancel_token=cancel_token,
                tracker=tracker,
            )
            tracker.step("旧 profile 已关闭", "ok")
        else:
            tracker.step("无需关闭旧 profile", "skip", "当前没有可关闭的 profile")

        try:
            current_url = safe_url(page)
        except Exception:
            current_url = ""
        authuser = extract_authuser(current_url) or authuser
        tracker.step("创建国家资料并提交卡/地址", "info")
        save_result, authuser, replayed = _save_credit_card(
            page,
            config,
            authuser=authuser,
            password=password,
            totp_secret=totp_secret,
            cancel_token=cancel_token,
        )
        extra.update(
            payment_method_rejected=save_result.payment_method_rejected,
            provider_error_code=save_result.provider_error_code,
            save_message=save_result.message,
            request_submitted_via="httpx" if replayed else "browser",
        )
        if save_result.payment_method_rejected:
            tracker.step(
                "银行卡被发卡行拒绝",
                "skip",
                f"{save_result.provider_error_code or '发卡行拒绝'}，继续校验地区",
            )
        else:
            tracker.step("卡/地址请求已提交", "ok")

        tracker.step("验证 Settings 最终地区", "info")
        final, authuser = _settings_snapshot_for(
            page, password, totp_secret, authuser, cancel_token
        )
        extra.update(
            country=final.country_code,
            payments_profile_id=final.profile_id,
            address_verified=_address_visible(final, config),
        )
        if final.country_code != target:
            result = tracker.result(
                False,
                f"请求已提交，但 Settings 当前地区为 "
                f"{final.country_name or final.country_code or '未知'}，尚未变成 {target}",
                step="verify_failed",
                extra=extra,
            )
            _record_result(account_id, result, extra)
            return result

        if save_result.payment_method_rejected:
            message = (
                f"地区已切换为 {final.country_name or target} ({target})；"
                f"发卡行拒绝绑卡 {save_result.provider_error_code or ''}，但账单地区已生效"
            ).strip()
        else:
            message = f"Payments 地区已切换为 {final.country_name or target} ({target})"
        tracker.step("最终地区验证通过", "ok", f"{final.country_name} ({target})")
        result = tracker.result(True, message, step="verified", extra=extra)
        _record_result(account_id, result, extra)
        return result
    except PaymentsPageStateError as exc:
        result = tracker.result(False, str(exc), step="page_state", extra=extra)
        _record_result(account_id, result, extra)
        return result
    except PaymentsProtocolError as exc:
        result = tracker.result(False, str(exc), step="protocol", extra=extra)
        _record_result(account_id, result, extra)
        return result
    except Exception as exc:
        logger.exception("[payments] 地区切换异常")
        result = tracker.result(False, f"Payments 地区切换异常: {exc}", step="error", extra=extra)
        _record_result(account_id, result, extra)
        return result


__all__ = ["change_payments_country_sync"]
