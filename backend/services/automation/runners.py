"""异步包装器 — 把 sync 函数挂到 executor 上，给 FastAPI router/WebSocket 使用。"""
from __future__ import annotations

import asyncio

from services.automation.core.device_signout_ops import signout_other_devices_sync
from services.automation.core.discover import discover_family_by_cookies
from services.automation.core.family_ops import (
    accept_family_invite_sync,
    create_family_group_sync,
    leave_family_group_sync,
    remove_family_member_sync,
    send_family_invite_sync,
)
from services.automation.core.google_one_ops import (
    enable_google_one_family_sharing_by_cookies,
)
from services.automation.core.login import auto_login_sync
from services.automation.core.password_ops import change_password_sync
from services.automation.core.payments_ops import (
    change_payments_country_sync,
    close_payments_profile_sync,
)
from services.automation.core.totp_rebind_ops import rebind_totp_sync
from services.automation.types import (
    AutomationResult,
    CancellationToken,
    FamilyDiscoverResult,
    bind_cancel_token,
    register_page_cancel_hook,
)
from services.browser import browser_manager


def _extract_cancel_token(args: tuple, kwargs: dict):
    token = kwargs.get("cancel_token")
    if token is not None:
        return token
    for arg in args:
        if isinstance(arg, CancellationToken):
            return arg
    return None


def _extract_target_page(args: tuple):
    if not args:
        return None
    first = args[0]
    if first is None:
        return None
    if (
        hasattr(first, "_run_cdp")
        or hasattr(first, "stop_loading")
        or hasattr(first, "run_js")
    ):
        return first
    return None


async def _run_sync(fn, *args, **kwargs):
    """Run a synchronous function in the default executor with cancellation propagation."""
    cancel_token = _extract_cancel_token(args, kwargs)
    target_page = _extract_target_page(args)

    def _invoke():
        if cancel_token is not None:
            cancel_token.check()
        unregister = (
            register_page_cancel_hook(target_page, cancel_token)
            if target_page is not None and cancel_token is not None
            else lambda: None
        )
        try:
            with bind_cancel_token(cancel_token):
                return fn(*args, **kwargs)
        finally:
            unregister()

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _invoke)


def _get_page_or_fail(profile_id: int, result_cls=AutomationResult):
    """Get page from browser_manager, or return a failure result."""
    page = browser_manager.get_page(profile_id)
    if not page:
        if result_cls is AutomationResult:
            return None, AutomationResult(success=False, message="浏览器未启动", step="init")
        else:
            return None, FamilyDiscoverResult(success=False, message="浏览器未启动")
    return page, None


async def run_auto_login(profile_id: int, email: str, password: str,
                         totp_secret: str = "", recovery_email: str = "",
                         verification_url: str = "", on_step=None,
                         cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        auto_login_sync, page, email, password, totp_secret,
        recovery_email, verification_url, on_step, cancel_token=cancel_token,
    )


async def run_create_family_group(profile_id: int, on_step=None,
                                  cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(create_family_group_sync, page, on_step,
                           cancel_token=cancel_token)


async def run_send_family_invite(profile_id: int, invite_email: str,
                                 on_step=None, cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(send_family_invite_sync, page, invite_email, on_step,
                           cancel_token=cancel_token)


async def run_accept_family_invite(profile_id: int, on_step=None,
                                   cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(accept_family_invite_sync, page, on_step,
                           cancel_token=cancel_token)


async def run_remove_family_member(profile_id: int, member_email: str,
                                   password: str = "", totp_secret: str = "",
                                   on_step=None, cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        remove_family_member_sync, page, member_email, password, totp_secret, on_step,
        cancel_token=cancel_token,
    )


async def run_leave_family_group(profile_id: int, password: str = "",
                                 totp_secret: str = "", on_step=None,
                                 cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        leave_family_group_sync, page, password, totp_secret, on_step,
        cancel_token=cancel_token,
    )


async def run_oauth(profile_id: int, on_step=None, password: str = "", totp_secret: str = "",
                    cancel_token=None) -> AutomationResult:
    """在已登录浏览器中自动完成 OAuth 授权"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    from services.oauth import oauth_sync
    return await _run_sync(oauth_sync, page, on_step, password, totp_secret,
                           cancel_token=cancel_token)


async def run_phone_verify(profile_id: int, validation_url: str, on_step=None,
                           cancel_token=None) -> AutomationResult:
    """在已登录浏览器中自动完成手机号验证。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    from services.oauth import auto_phone_verify_sync
    result = await _run_sync(
        auto_phone_verify_sync, page, validation_url, on_step, cancel_token=cancel_token,
    )
    return AutomationResult(
        success=result.get("success", False),
        message=result.get("message", ""),
        step="phone_verify",
        extra=result,
    )


async def run_change_payments_country(
    profile_id: int,
    account_id: int,
    payment_config: dict,
    password: str,
    totp_secret: str = "",
    target_country: str = "US",
    email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """切换 Payments 账单地区，最终以 Settings 可见国家为准。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        change_payments_country_sync,
        page,
        payment_config,
        password,
        totp_secret,
        target_country=target_country,
        account_id=account_id,
        email=email,
        on_step=on_step,
        cancel_token=cancel_token,
    )


async def run_close_payments_profile(
    profile_id: int,
    email: str,
    pwd: str,
    totp_secret: str = "",
    recovery_email: str = "",
    account_id: int | None = None,
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """关闭 Payments profile；不要求或提交任何银行卡/账单配置。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        close_payments_profile_sync,
        page,
        pwd,
        totp_secret,
        recovery_email=recovery_email,
        account_id=account_id,
        email=email,
        on_step=on_step,
        cancel_token=cancel_token,
    )


async def run_enable_google_one_family_sharing(
    account_id: int,
    saved_cookies_json: str = "",
    profile_id: int | None = None,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """开启管理号的 Share Google One with family（纯 HTTP 优先 + 运行中浏览器兜底）。"""
    return await _run_sync(
        enable_google_one_family_sharing_by_cookies,
        account_id,
        saved_cookies_json,
        profile_id,
        email,
        password,
        totp_secret,
        recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
    )


async def run_discover_family(
    account_id: int,
    saved_cookies_json: str = "",
    profile_id: int | None = None,
    email: str = "",
    password: str = "",
    totp_secret: str = "",
    recovery_email: str = "",
    cancel_token=None,
) -> FamilyDiscoverResult:
    """在工作线程中执行家庭组发现并绑定取消令牌。"""
    return await _run_sync(
        discover_family_by_cookies,
        account_id,
        saved_cookies_json,
        profile_id,
        email,
        password,
        totp_secret,
        recovery_email,
        cancel_token=cancel_token,
    )


async def run_change_password(
    profile_id: int,
    email: str,
    current_password: str,
    new_password: str,
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """在运行中的浏览器内执行 Google 账号改密。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        change_password_sync,
        page,
        email,
        current_password,
        new_password,
        totp_secret,
        recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
    )


async def run_rebind_totp(
    profile_id: int,
    email: str,
    current_password: str,
    old_totp_secret: str,
    recovery_email: str = "",
    account_id: int | None = None,
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """在运行中的浏览器内执行 Google Authenticator 2FA 换绑。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        rebind_totp_sync,
        page,
        email,
        current_password,
        old_totp_secret,
        recovery_email,
        account_id,
        on_step=on_step,
        cancel_token=cancel_token,
    )


async def run_signout_other_devices(
    profile_id: int,
    email: str,
    current_password: str,
    totp_secret: str = "",
    recovery_email: str = "",
    on_step=None,
    cancel_token=None,
) -> AutomationResult:
    """在运行中的浏览器内登出除当前会话外的 Google 设备。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_sync(
        signout_other_devices_sync,
        page,
        email=email,
        current_password=current_password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
    )
