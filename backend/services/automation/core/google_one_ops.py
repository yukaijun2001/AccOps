"""Google One 家庭共享（Share Google One with family）自动化逻辑。

执行策略：
1. 纯 HTTP 协议优先：读取运行中浏览器或数据库保存的 Cookies，调用 GoogleOneAPI
   - `GnhH7e` 查询家庭组管理员身份与当前共享状态（若已开启直接幂等返回）
   - `F4mztc` 开启 Share Google One with family，随后再调 `GnhH7e` 复核生效
2. 浏览器 UI 兜底：若纯 HTTP 遇到 Cookies 过期 / 缺 thykhd / RPC 异常 / 状态待确认，
   且账号浏览器已启动，则打开 `https://one.google.com/settings?expand=family&hl=en`
   （必要时自动补登 Google），展开 `Manage family settings` 并开启
   `Share Google One with family` 开关。
"""
from __future__ import annotations

import json
import logging
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from core.constants import GOOGLE_ONE_SETTINGS_URL
from core.parsing import with_google_hl
from services.automation.core._shared import get_profile_id_from_page
from services.automation.types import (
    AutomationResult,
    CancelledError,
    ErrorCode,
    StepTracker,
    bind_cancel_token,
    check_active_cancel,
    get_active_cancel_token,
    register_page_cancel_hook,
    sleep_active_cancel,
)
from services.browser import (
    _sanitize_url_for_display,
    browser_manager,
    login_with_detail,
)
from services.family_api import FamilyAPI
from services.google_one_api import GoogleOneAPI, RPCError, TokenError
from services.page_wait import safe_navigate, safe_url_for_log, wait_page_stable

logger = logging.getLogger(__name__)

_LOGIN_ERROR_CODE_MAP: dict[str, ErrorCode] = {
    "captcha_required": ErrorCode.CAPTCHA_REQUIRED,
    "manual_verification_required": ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    "invalid_credentials": ErrorCode.INVALID_CREDENTIALS,
    "login_rejected": ErrorCode.LOGIN_REJECTED,
    "account_abandoned": ErrorCode.ACCOUNT_ABANDONED,
}

# 多语言折叠栏匹配词（小写比对）
_FAMILY_SETTINGS_LABELS = (
    "manage family settings",
    "管理家庭设置",
    "管理家庭群組設定",
    "管理家人群组设置",
    "ファミリー設定を管理",
    "가족 설정 관리",
    "gérer les paramètres familiaux",
    "administrar la configuración familiar",
    "gerenciar configurações da família",
    "familieneinstellungen verwalten",
    "quản lý chế độ cài đặt gia đình",
    "управление настройками семейной группы",
    "aile ayarlarını yönet",
    "kelola setelan keluarga",
    "จัดการการตั้งค่าครอบครัว",
)

# 多语言共享开关匹配词（小写比对）
_SHARE_SWITCH_LABELS = (
    "share google one with family",
    "与家人共享 google one",
    "与家庭群组共享 google one",
    "與家庭群組共用 google one",
    "與家人共用 google one",
    "ファミリーと google one を共有",
    "가족과 google one 공유",
    "partager google one avec",
    "compartir google one con",
    "compartilhar o google one com",
    "google one mit der familie teilen",
    "chia sẻ google one với gia đình",
    "открыть доступ к google one",
    "google one'ı ailenizle paylaşın",
    "bagikan google one dengan keluarga",
    "แชร์ google one กับครอบครัว",
)

# 可能弹出的确认弹窗按钮文案（小写）
_CONFIRM_DIALOG_LABELS = (
    "share",
    "turn on",
    "enable",
    "confirm",
    "continue",
    "ok",
    "got it",
    "共享",
    "共用",
    "开启",
    "開啟",
    "启用",
    "啟用",
    "确定",
    "確定",
    "确认",
    "確認",
    "继续",
    "繼續",
)

_CANCEL_DIALOG_LABELS = (
    "cancel",
    "close",
    "not now",
    "no thanks",
    "dismiss",
    "取消",
    "关闭",
    "關閉",
    "以后再说",
    "稍后再说",
)


def _check_cancelled(tracker: StepTracker, cancel_token) -> AutomationResult | None:
    token = cancel_token if cancel_token is not None else get_active_cancel_token()
    if token is not None and token.is_cancelled:
        return tracker.result(
            False,
            "操作已被取消",
            step="cancelled",
            error_code=ErrorCode.CANCELLED,
        )
    return None


def _parse_cookies_json(raw: str) -> dict[str, str]:
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {str(k): str(v) for k, v in parsed.items() if k and v is not None}


def _query_family_membership(cookies: dict[str, str]) -> dict[str, Any] | None:
    """用 Google 家庭组协议核验真实建组与管理员状态，避免 GnhH7e 的 None 被误判。"""
    if not cookies:
        return None
    try:
        with FamilyAPI(cookies) as api:
            return api.query_members()
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[google-one] 家庭组身份复核失败，保留 RPC 状态: %s", exc)
        return None


def _is_google_login_url(url: str) -> bool:
    if not url:
        return False
    parsed = urlparse(url)
    host = (parsed.netloc or "").lower()
    path = (parsed.path or "").lower()
    if "accounts.google." in host:
        return True
    return "/servicelogin" in path or "/signin" in path


def _inspect_family_sharing_ui(page) -> dict[str, Any]:
    """在 one.google.com/settings 页面上探测 Manage family settings 折叠栏与共享开关。"""
    js = r"""
    const familyLabels = JSON.parse(arguments[0]);
    const switchLabels = JSON.parse(arguments[1]);

    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const isVisible = (el) => {
      if (!el) return false;
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') {
        return false;
      }
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };

    const matchAny = (text, labels) => {
      const t = norm(text);
      if (!t) return false;
      return labels.some((kw) => t.includes(kw));
    };

    // 1. 查找 Manage family settings 折叠栏按钮
    let accordion = null;
    const accordionCandidates = Array.from(
      document.querySelectorAll('button[jsname="mgE2mc"], [role="button"][jsname="mgE2mc"]')
    );
    for (const btn of accordionCandidates) {
      const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label'));
      if (matchAny(text, familyLabels) || text.includes('group_add')) {
        accordion = btn;
        break;
      }
    }
    if (!accordion) {
      for (const btn of document.querySelectorAll('button, [role="button"]')) {
        const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label'));
        if (matchAny(text, familyLabels)) {
          accordion = btn;
          break;
        }
      }
    }

    // 2. 查找 Share Google One with family 开关
    let sw =
      document.querySelector('[jsname="RwD44b"] button[role="switch"]') ||
      document.querySelector('[jsname="RwD44b"] [role="switch"]') ||
      document.querySelector('button[role="switch"][jslog^="70969;"]') ||
      document.querySelector('[role="switch"][jslog^="70969;"]');

    if (!sw) {
      const switches = Array.from(document.querySelectorAll('[role="switch"]'));
      for (const el of switches) {
        const label = norm(el.getAttribute('aria-label') || el.innerText || '');
        if (matchAny(label, switchLabels)) {
          sw = el;
          break;
        }
        let parent = el.parentElement;
        for (let depth = 0; depth < 4 && parent; depth += 1) {
          if (matchAny(parent.innerText || '', switchLabels)) {
            sw = el;
            break;
          }
          parent = parent.parentElement;
        }
        if (sw) break;
      }
    }

    const accordionExpanded = accordion
      ? String(accordion.getAttribute('aria-expanded') || '').toLowerCase() === 'true'
      : null;

    const checkedAttr = sw ? String(sw.getAttribute('aria-checked') || '').toLowerCase() : '';
    const disabled = sw
      ? Boolean(sw.disabled) || String(sw.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
      : false;

    return {
      found_accordion: Boolean(accordion),
      accordion_expanded: accordionExpanded,
      found_switch: Boolean(sw),
      switch_visible: sw ? isVisible(sw) : false,
      checked: checkedAttr === 'true' ? true : (checkedAttr === 'false' ? false : null),
      disabled,
    };
    """
    try:
        res = page.run_js(
            js,
            json.dumps(_FAMILY_SETTINGS_LABELS, ensure_ascii=False),
            json.dumps(_SHARE_SWITCH_LABELS, ensure_ascii=False),
        )
        return res if isinstance(res, dict) else {}
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[google-one:ui] inspect error: %s", exc)
        return {}


def _click_family_accordion(page) -> bool:
    """点击展开 Manage family settings 折叠栏。"""
    js = r"""
    const familyLabels = JSON.parse(arguments[0]);
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const matchAny = (text, labels) => {
      const t = norm(text);
      return Boolean(t) && labels.some((kw) => t.includes(kw));
    };

    let accordion = null;
    for (const btn of document.querySelectorAll('button[jsname="mgE2mc"], [role="button"][jsname="mgE2mc"]')) {
      const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label'));
      if (matchAny(text, familyLabels) || text.includes('group_add')) {
        accordion = btn;
        break;
      }
    }
    if (!accordion) {
      for (const btn of document.querySelectorAll('button, [role="button"]')) {
        const text = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label'));
        if (matchAny(text, familyLabels)) {
          accordion = btn;
          break;
        }
      }
    }
    if (!accordion) return false;
    accordion.scrollIntoView({ behavior: 'instant', block: 'center' });
    accordion.click();
    return true;
    """
    try:
        return bool(page.run_js(
            js,
            json.dumps(_FAMILY_SETTINGS_LABELS, ensure_ascii=False),
        ))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[google-one:ui] click accordion error: %s", exc)
        return False


def _click_share_switch(page) -> bool:
    """滚动并点击 Share Google One with family 开关。"""
    js = r"""
    const switchLabels = JSON.parse(arguments[0]);
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const matchAny = (text, labels) => {
      const t = norm(text);
      return Boolean(t) && labels.some((kw) => t.includes(kw));
    };

    let sw =
      document.querySelector('[jsname="RwD44b"] button[role="switch"]') ||
      document.querySelector('[jsname="RwD44b"] [role="switch"]') ||
      document.querySelector('button[role="switch"][jslog^="70969;"]') ||
      document.querySelector('[role="switch"][jslog^="70969;"]');

    if (!sw) {
      for (const el of document.querySelectorAll('[role="switch"]')) {
        const label = norm(el.getAttribute('aria-label') || el.innerText || '');
        if (matchAny(label, switchLabels)) {
          sw = el;
          break;
        }
        let parent = el.parentElement;
        for (let depth = 0; depth < 4 && parent; depth += 1) {
          if (matchAny(parent.innerText || '', switchLabels)) {
            sw = el;
            break;
          }
          parent = parent.parentElement;
        }
        if (sw) break;
      }
    }
    if (!sw) return false;
    sw.scrollIntoView({ behavior: 'instant', block: 'center' });
    sw.click();
    return true;
    """
    try:
        return bool(page.run_js(
            js,
            json.dumps(_SHARE_SWITCH_LABELS, ensure_ascii=False),
        ))
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[google-one:ui] click switch error: %s", exc)
        return False


def _click_confirm_dialog_if_present(page) -> str | None:
    """若开启共享后出现二次确认弹窗，自动点击确认按钮并返回其文本。"""
    js = r"""
    const confirmLabels = JSON.parse(arguments[0]);
    const cancelLabels = JSON.parse(arguments[1]);
    const norm = (s) => (s || '').replace(/\s+/g, ' ').trim().toLowerCase();
    const isVisible = (el) => {
      const style = window.getComputedStyle(el);
      if (style.display === 'none' || style.visibility === 'hidden' || style.opacity === '0') return false;
      const rect = el.getBoundingClientRect();
      return rect.width > 0 && rect.height > 0;
    };

    const dialogs = Array.from(document.querySelectorAll('[role="dialog"], [role="alertdialog"]')).filter(isVisible);
    for (const dialog of dialogs) {
      const buttons = Array.from(dialog.querySelectorAll('button, [role="button"]')).filter(isVisible);
      for (const btn of buttons) {
        if (btn.disabled || String(btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
          continue;
        }
        const label = norm(btn.innerText || btn.textContent || btn.getAttribute('aria-label'));
        if (!label) continue;
        if (cancelLabels.some((kw) => label === kw || label.includes(kw))) continue;
        if (confirmLabels.some((kw) => label === kw || label.includes(kw))) {
          btn.click();
          return label;
        }
      }
    }
    return null;
    """
    try:
        res = page.run_js(
            js,
            json.dumps(_CONFIRM_DIALOG_LABELS, ensure_ascii=False),
            json.dumps(_CANCEL_DIALOG_LABELS, ensure_ascii=False),
        )
        return str(res) if res else None
    except CancelledError:
        raise
    except Exception as exc:
        check_active_cancel()
        logger.debug("[google-one:ui] dialog check error: %s", exc)
        return None


def _enable_family_sharing_via_browser(
    page,
    tracker: StepTracker,
    *,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    cancel_token=None,
    family_admin_verified: bool = False,
) -> AutomationResult:
    """浏览器 UI 兜底开启 Share Google One with family。"""
    if cancelled := _check_cancelled(tracker, cancel_token):
        return cancelled

    settings_url = with_google_hl(f"{GOOGLE_ONE_SETTINGS_URL}?expand=family")
    tracker.step("打开 Google One 设置页", "info", settings_url)
    safe_navigate(page, settings_url, min_wait=2.0)

    current_url = safe_url_for_log(page, max_len=0)
    if _is_google_login_url(current_url):
        if not (email and password):
            return tracker.result(
                False,
                "浏览器当前未登录 Google，请先登录主号后再试",
                step="auth_expired",
                extra={
                    "current_url": _sanitize_url_for_display(current_url),
                    "needs_manual": True,
                    "method": "browser",
                },
                error_code=ErrorCode.COOKIES_EXPIRED,
            )

        tracker.step("检测到登录页，自动补登 Google", "info", email)
        outcome = login_with_detail(
            page,
            email,
            password,
            totp_secret,
            recovery_email,
            on_step=tracker.step,
            cancel_token=cancel_token,
        )
        if not outcome.success:
            err_code = _LOGIN_ERROR_CODE_MAP.get(outcome.error_code)
            extra: dict[str, Any] = {
                "needs_manual": outcome.needs_manual,
                "current_url": outcome.url,
                "method": "browser",
            }
            if outcome.error_code:
                extra["reason_code"] = outcome.error_code
            return tracker.result(
                False,
                outcome.reason or "Google 补登失败，请打开远程桌面 (noVNC) 查看页面状态",
                step=outcome.step or "login",
                extra=extra,
                error_code=err_code,
            )

        if cancelled := _check_cancelled(tracker, cancel_token):
            return cancelled

        tracker.step("补登成功，重新打开 Google One 设置页", "info", settings_url)
        safe_navigate(page, settings_url, min_wait=2.0)

    # 等待设置页关键元素渲染完成
    state: dict[str, Any] = {}
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        if cancelled := _check_cancelled(tracker, cancel_token):
            return cancelled
        state = _inspect_family_sharing_ui(page)
        if state.get("found_switch") or state.get("found_accordion"):
            break
        sleep_active_cancel(0.6, cancel_token)

    # 若折叠栏未展开或开关不可见，点击展开 Manage family settings
    if state.get("found_accordion") and (
        state.get("accordion_expanded") is False or not state.get("switch_visible")
    ):
        tracker.step("展开 Manage family settings", "info")
        if _click_family_accordion(page):
            sleep_active_cancel(1.2, cancel_token)
            wait_page_stable(page, timeout=5)
            state = _inspect_family_sharing_ui(page)

    if not state.get("found_switch"):
        display_url = _sanitize_url_for_display(safe_url_for_log(page, max_len=0))
        reason = (
            "已确认该账号是 Google 家庭组管理员，但 Google One 设置页没有可共享的开关；"
            "请确认该账号已订阅可共享的 Google One 会员且所在地区支持家庭共享"
            if family_admin_verified
            else "未在 Google One 设置页找到 Share Google One with family 开关，"
            "请确认主号已创建家庭组并开通 Google One 会员"
        )
        return tracker.result(
            False,
            reason,
            step="switch_not_found",
            extra={"current_url": display_url, "needs_manual": True, "method": "browser"},
        )

    if state.get("checked") is True:
        tracker.step("检查 Google One 家庭共享开关", "ok", "已开启，无需重复操作")
        return tracker.result(
            True,
            "Google One 家庭共享已开启，无需重复操作",
            extra={"already_enabled": True, "sharing_enabled": True, "method": "browser"},
        )

    if state.get("disabled"):
        display_url = _sanitize_url_for_display(safe_url_for_log(page, max_len=0))
        reason = (
            "已确认该账号是 Google 家庭组管理员，但当前账号没有可开启家庭共享的 Google One 会员资格"
            if family_admin_verified
            else "Google One 家庭共享开关当前不可操作，请确认主号已创建家庭组并开通可共享的 Google One 会员"
        )
        return tracker.result(
            False,
            reason,
            step="switch_disabled",
            extra={"current_url": display_url, "needs_manual": True, "method": "browser"},
        )

    tracker.step("点击开启 Share Google One with family", "info")
    if not _click_share_switch(page):
        display_url = _sanitize_url_for_display(safe_url_for_log(page, max_len=0))
        return tracker.result(
            False,
            "点击共享开关失败，请打开远程桌面 (noVNC) 手动确认",
            step="click_failed",
            extra={"current_url": display_url, "needs_manual": True, "method": "browser"},
        )

    # 等待开关变为 aria-checked="true"，期间若弹出确认框则自动确认
    toggle_deadline = time.monotonic() + 12.0
    confirmed_dialog = False
    while time.monotonic() < toggle_deadline:
        if cancelled := _check_cancelled(tracker, cancel_token):
            return cancelled

        if not confirmed_dialog:
            clicked_label = _click_confirm_dialog_if_present(page)
            if clicked_label:
                confirmed_dialog = True
                tracker.step("确认开启共享弹窗", "ok", clicked_label)

        current_state = _inspect_family_sharing_ui(page)
        if current_state.get("checked") is True:
            # 稍等片刻复核，防止后端拒绝后开关回弹
            sleep_active_cancel(0.8, cancel_token)
            recheck_state = _inspect_family_sharing_ui(page)
            if recheck_state.get("checked") is True:
                tracker.step("开启 Share Google One with family", "ok", "页面开关已确认开启")
                return tracker.result(
                    True,
                    "已开启 Share Google One with family",
                    extra={
                        "already_enabled": False,
                        "sharing_enabled": True,
                        "method": "browser",
                    },
                )
        sleep_active_cancel(0.6, cancel_token)

    display_url = _sanitize_url_for_display(safe_url_for_log(page, max_len=0))
    return tracker.result(
        False,
        "已点击共享开关，但未确认开启生效，请打开远程桌面 (noVNC) 检查页面状态",
        step="toggle_verify_failed",
        extra={"current_url": display_url, "needs_manual": True, "method": "browser"},
    )


def enable_google_one_family_sharing_by_cookies(
    account_id: int,
    saved_cookies_json: str = "",
    profile_id: int | None = None,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
    page=None,
) -> AutomationResult:
    """开启管理号的 Share Google One with family（纯 HTTP 优先 + 运行中浏览器兜底）。"""
    tracker = StepTracker("google_one_share", on_step)
    if cancelled := _check_cancelled(tracker, cancel_token):
        return cancelled

    browser_running = bool(profile_id and browser_manager.is_running(profile_id))
    browser_page = page if page is not None else (
        browser_manager.get_page(profile_id) if browser_running and profile_id else None
    )

    cookies: dict[str, str] = {}
    family_admin_verified = False
    cookie_source = ""
    if browser_running and profile_id:
        cookies = browser_manager.get_cookies(profile_id)
        if cookies:
            cookie_source = "运行中浏览器"

    if not cookies:
        cookies = _parse_cookies_json(saved_cookies_json)
        if cookies:
            cookie_source = "已保存 Cookies"

    if cookies:
        tracker.step("读取登录态", "ok", f"{cookie_source} ({len(cookies)} 项)")
        try:
            with GoogleOneAPI(cookies) as api:
                if cancelled := _check_cancelled(tracker, cancel_token):
                    return cancelled

                tracker.step("查询 Google One 家庭共享状态", "info", "RPC GnhH7e")
                info = api.query_family_sharing()

                if info["sharing_enabled"]:
                    tracker.step("查询 Google One 家庭共享状态", "ok", "已开启，无需重复操作")
                    return tracker.result(
                        True,
                        "Google One 家庭共享已开启，无需重复操作",
                        extra={
                            "already_enabled": True,
                            "sharing_enabled": True,
                            "is_family_manager": info["is_family_manager"],
                            "availability_code": info["availability_code"],
                            "method": "rpc",
                        },
                    )

                # GnhH7e 是订阅视角：缺少 Google One 会员时管理员字段可能是 None。
                # 用独立家庭组协议确认真实身份，不能把 None 当成“不是管理员”。
                if info["is_family_manager"] is not True:
                    tracker.step("校验管理号资格", "info", "核对 Google 家庭组管理员身份")
                    family_membership = _query_family_membership(cookies)
                    if family_membership is not None:
                        if not family_membership.get("has_family"):
                            tracker.step("校验管理号资格", "fail", "当前账号尚未创建 Google 家庭组")
                            return tracker.result(
                                False,
                                "当前账号尚未创建 Google 家庭组，无法开启 Google One 家庭共享",
                                step="no_family_group",
                                extra={
                                    "has_family": False,
                                    "is_family_manager": False,
                                    "sharing_enabled": False,
                                    "method": "family_rpc",
                                },
                            )
                        if not family_membership.get("is_admin"):
                            tracker.step("校验管理号资格", "fail", "当前账号是家庭成员，不是管理员")
                            return tracker.result(
                                False,
                                "当前账号不是 Google 家庭组管理员，无法开启 Google One 家庭共享",
                                step="not_manager",
                                extra={
                                    "has_family": True,
                                    "is_family_manager": False,
                                    "sharing_enabled": False,
                                    "method": "family_rpc",
                                },
                            )
                        info["is_family_manager"] = True
                        info["family_group_verified"] = True
                        tracker.step("校验管理号资格", "ok", "已确认当前账号是 Google 家庭组管理员")

                family_admin_verified = info["is_family_manager"] is True
                if info["has_family_section"] and info["is_family_manager"] is False:
                    tracker.step("校验管理号资格", "fail", "非家庭组管理员或尚未创建家庭组")
                    return tracker.result(
                        False,
                        "当前账号不是家庭组管理员或尚未创建家庭组，无法开启 Google One 家庭共享",
                        step="not_manager",
                        extra={
                            "is_family_manager": False,
                            "sharing_enabled": False,
                            "availability_code": info["availability_code"],
                            "method": "rpc",
                        },
                    )

                # 开启前显式检查 Google One 订阅资格。GnhH7e 的家庭共享字段、
                # Google One 设置页共享开关，任一能证明会员/共享资格才继续；
                # 仅“是家庭组管理员”不足以开启该功能。
                has_google_one_entitlement = bool(
                    info["sharing_enabled"]
                    or info["sharing_available"]
                    or info.get("dom_sharing_enabled") is not None
                )
                if (
                    browser_page is None
                    and info["is_family_manager"] is True
                    and not has_google_one_entitlement
                ):
                    tracker.step(
                        "检查 Google One 订阅",
                        "fail",
                        "当前账号未检测到有效的 Google One 订阅",
                    )
                    return tracker.result(
                        False,
                        "当前账号未检测到有效的 Google One 订阅，无法开启 Share Google One with family；"
                        "请先订阅 Google One，或确认现有订阅支持家庭共享后再试",
                        step="no_google_one_subscription",
                        extra={
                            "has_google_one_subscription": False,
                            "is_family_manager": True,
                            "sharing_enabled": False,
                            "availability_code": info["availability_code"],
                            "method": "rpc",
                        },
                        error_code=ErrorCode.NO_GOOGLE_ONE_SUBSCRIPTION,
                    )

                if not info["has_family_section"] or not info["sharing_available"]:
                    if browser_page is not None:
                        tracker.step(
                            "纯 HTTP 状态需页面确认",
                            "info",
                            f"availability={info['availability_code']}，切换浏览器检查",
                        )
                    else:
                        if info["is_family_manager"] is True:
                            detail = (
                                "已确认当前账号是 Google 家庭组管理员，但 Google One 未返回可开启家庭共享的会员资格；"
                                "请确认该账号已订阅可共享的 Google One 会员且所在地区支持"
                            )
                        elif not info["has_family_section"]:
                            detail = (
                                "未检测到 Google One 家庭共享设置，"
                                "请确认主号已创建家庭组并开通 Google One 会员"
                            )
                        else:
                            detail = (
                                "当前账号暂不支持开启 Google One 家庭共享"
                                "（请确认已开通可共享的 Google One 会员且家庭组状态正常）"
                            )
                        return tracker.result(
                            False,
                            detail,
                            step="not_available",
                            extra={
                                "is_family_manager": info["is_family_manager"],
                                "sharing_enabled": False,
                                "availability_code": info["availability_code"],
                                "method": "rpc",
                            },
                        )
                else:
                    if cancelled := _check_cancelled(tracker, cancel_token):
                        return cancelled

                    tracker.step("开启 Share Google One with family", "info", "RPC F4mztc")
                    verified = api.set_family_sharing(True)
                    if verified["success"]:
                        tracker.step("开启 Share Google One with family", "ok", "RPC GnhH7e 复核已生效")
                        return tracker.result(
                            True,
                            "已开启 Share Google One with family",
                            extra={
                                "already_enabled": False,
                                "sharing_enabled": True,
                                "is_family_manager": verified["is_family_manager"],
                                "availability_code": verified.get("availability_code"),
                                "method": "rpc",
                            },
                        )

                    if browser_page is not None:
                        tracker.step("RPC 复核未生效", "info", "切换浏览器页面兜底确认")
                    else:
                        return tracker.result(
                            False,
                            "已发送开启请求，但复核结果仍未生效，请启动浏览器在 Google One 设置页确认",
                            step="verify_failed",
                            extra={
                                "sharing_enabled": verified.get("sharing_enabled", False),
                                "availability_code": verified.get("availability_code"),
                                "method": "rpc",
                            },
                            error_code=ErrorCode.RPC_ERROR,
                        )
        except CancelledError:
            raise
        except TokenError as exc:
            check_active_cancel(cancel_token)
            if browser_page is not None:
                tracker.step("纯 HTTP 凭证不可用", "info", f"{exc}，切换浏览器兜底")
            else:
                return tracker.result(
                    False,
                    f"{exc}（请先启动浏览器登录主号后再试）",
                    step="auth_expired",
                    error_code=ErrorCode.COOKIES_EXPIRED,
                )
        except RPCError as exc:
            check_active_cancel(cancel_token)
            if browser_page is not None:
                tracker.step("纯 HTTP RPC 异常", "info", f"{exc}，切换浏览器兜底")
            else:
                return tracker.result(
                    False,
                    f"Google One RPC 调用失败: {exc}",
                    step="rpc",
                    error_code=ErrorCode.RPC_ERROR,
                )
        except httpx.HTTPError as exc:
            check_active_cancel(cancel_token)
            if browser_page is not None:
                tracker.step("纯 HTTP 请求异常", "info", f"{exc}，切换浏览器兜底")
            else:
                return tracker.result(
                    False,
                    f"请求 Google One 网络异常: {exc}",
                    step="network",
                    error_code=ErrorCode.NETWORK_ERROR,
                )
        except Exception as exc:
            check_active_cancel(cancel_token)
            if browser_page is not None:
                tracker.step("纯 HTTP 执行异常", "info", f"{exc}，切换浏览器兜底")
            else:
                return tracker.result(
                    False,
                    f"开启 Google One 家庭共享异常: {exc}",
                    step="error",
                )
    else:
        if browser_page is None:
            return tracker.result(
                False,
                "未找到可用的登录 Cookies，请先启动浏览器登录主号后再试",
                step="cookies",
                error_code=ErrorCode.COOKIES_EXPIRED,
            )
        tracker.step("未读取到有效 Cookies", "info", "直接通过运行中浏览器执行")

    if browser_page is None:
        return tracker.result(
            False,
            "无法连接运行中的浏览器，请启动主号浏览器后重试",
            step="browser_not_running",
            error_code=ErrorCode.BROWSER_NOT_RUNNING,
        )

    if cancelled := _check_cancelled(tracker, cancel_token):
        return cancelled

    active_token = cancel_token if cancel_token is not None else get_active_cancel_token()
    unregister_page_hook = register_page_cancel_hook(browser_page, active_token)
    try:
        with bind_cancel_token(active_token):
            return _enable_family_sharing_via_browser(
                browser_page,
                tracker,
                email=email,
                password=password,
                totp_secret=totp_secret,
                recovery_email=recovery_email,
                cancel_token=active_token,
                family_admin_verified=family_admin_verified,
            )
    finally:
        unregister_page_hook()


def enable_google_one_family_sharing_sync(
    page,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """基于已启动浏览器页面开启 Share Google One with family（优先 RPC，自动兜底 UI）。"""
    profile_id = get_profile_id_from_page(page)
    return enable_google_one_family_sharing_by_cookies(
        account_id=0,
        saved_cookies_json="",
        profile_id=profile_id or None,
        email=email,
        password=password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
        page=page,
    )
