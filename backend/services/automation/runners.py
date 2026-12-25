"""异步包装器 — 把 sync 函数挂到 executor 上，给 FastAPI router/WebSocket 使用。"""
from __future__ import annotations

import asyncio

from services.account_abandoned import (
    ABANDONED_STOP_MESSAGE,
    disable_manual_handoff,
    is_account_abandoned,
    is_account_abandoned_by_profile,
    is_account_abandoned_error,
    mark_account_abandoned_by_profile,
)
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
from services.automation.core.home_address_ops import ensure_home_address_removed_sync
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
    CancelledError,
    ErrorCode,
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


def _finalize_abandoned_result(result, profile_id: int | None):
    """废弃号结果统一停止人工接管并自动落库黄色状态。"""
    if result is not None and is_account_abandoned_error(result):
        disable_manual_handoff(result)
        mark_account_abandoned_by_profile(profile_id)
    return result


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


async def _run_guarded_sync(
    fn,
    *args,
    guard_page=None,
    guard_profile_id: int | None = None,
    guard_email: str = "",
    guard_password: str = "",
    guard_totp_secret: str = "",
    guard_recovery_email: str = "",
    guard_on_step=None,
    guard_failure_adapter=None,
    **fn_kwargs,
):
    """先执行 Home address 强制门禁，只有复核通过才调用原同步业务函数。"""
    page = guard_page or _extract_target_page(args)
    if page is None:
        result = AutomationResult(success=False, message="浏览器未启动", step="init")
        return guard_failure_adapter(result) if guard_failure_adapter else result

    cancel_token = fn_kwargs.get("cancel_token")

    def _invoke_guarded(_target_page, cancel_token=None):
        if guard_profile_id is not None and is_account_abandoned_by_profile(guard_profile_id):
            blocked = AutomationResult(
                success=False,
                message=ABANDONED_STOP_MESSAGE,
                step="account_abandoned",
                extra={"needs_manual": False},
                error_code=ErrorCode.ACCOUNT_ABANDONED,
            )
            return guard_failure_adapter(blocked) if guard_failure_adapter else blocked

        gate = ensure_home_address_removed_sync(
            page,
            profile_id=guard_profile_id,
            email=guard_email,
            password=guard_password,
            totp_secret=guard_totp_secret,
            recovery_email=guard_recovery_email,
            on_step=guard_on_step,
            cancel_token=cancel_token,
        )
        if gate is not None:
            return guard_failure_adapter(gate) if guard_failure_adapter else gate
        return fn(*args, **fn_kwargs)

    # 把 page 放在第一个位置，让 _run_sync 同时注册取消时中断页面加载的 hook。
    acquired_activity = False
    if guard_profile_id is not None:
        acquire_activity = getattr(browser_manager, "acquire_activity", None)
        if callable(acquire_activity):
            try:
                acquired_activity = bool(
                    acquire_activity(guard_profile_id, action="home_address_preflight")
                )
            except TypeError:
                acquired_activity = bool(acquire_activity(guard_profile_id))
    try:
        result = await _run_sync(_invoke_guarded, page, cancel_token=cancel_token)
        return _finalize_abandoned_result(result, guard_profile_id)
    finally:
        if acquired_activity:
            browser_manager.release_activity(guard_profile_id)


def _discover_gate_failure(result: AutomationResult) -> FamilyDiscoverResult:
    return FamilyDiscoverResult(
        success=False,
        message=result.message,
        cookies_expired=result.error_code == ErrorCode.COOKIES_EXPIRED,
        error_code=result.error_code,
        extra=dict(result.extra or {}),
    )


async def _get_or_launch_page(
    profile_id: int | None,
    account_id: int | None,
    cancel_token,
) -> tuple[object | None, int | None]:
    """为可能走纯 HTTP 的操作准备浏览器；拿不到页面时返回 (None, None)。"""
    from services.automation.browser_profiles import (
        ensure_account_browser_profile,
        get_browser_profile,
    )

    profile = None
    if profile_id is not None:
        page = browser_manager.get_page(profile_id)
        if page:
            return page, profile_id
        profile = get_browser_profile(profile_id)
    elif account_id is not None:
        profile, _ = ensure_account_browser_profile(account_id)
        profile_id = profile.id

    if profile is None or profile_id is None:
        return None, None
    try:
        await browser_manager.launch(
            profile,
            wait_timeout=30,
            cancel_token=cancel_token,
        )
    except CancelledError:
        raise
    except Exception as exc:
        # launch 与外部启动并发时可能报“已在运行”；只要最终能拿到 page 就继续。
        page = browser_manager.get_page(profile_id)
        if page:
            return page, profile_id
        raise RuntimeError(f"浏览器启动失败: {exc}") from exc
    page = browser_manager.get_page(profile_id)
    return page, profile_id


def _get_page_or_fail(profile_id: int, result_cls=AutomationResult):
    """Get page from browser_manager, or return a failure result."""
    if is_account_abandoned_by_profile(profile_id):
        if result_cls is AutomationResult:
            return None, AutomationResult(
                success=False,
                message=ABANDONED_STOP_MESSAGE,
                step="account_abandoned",
                extra={"needs_manual": False},
                error_code=ErrorCode.ACCOUNT_ABANDONED,
            )
        return None, FamilyDiscoverResult(
            success=False,
            message=ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": False},
        )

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
    return await _run_guarded_sync(
        auto_login_sync, page, email, password, totp_secret,
        recovery_email, verification_url, on_step, cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
    )


async def run_create_family_group(profile_id: int, on_step=None,
                                  cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_guarded_sync(
        create_family_group_sync, page, on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_on_step=on_step,
    )


async def run_send_family_invite(profile_id: int, invite_email: str,
                                 on_step=None, cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_guarded_sync(
        send_family_invite_sync, page, invite_email, on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_on_step=on_step,
    )


async def run_accept_family_invite(profile_id: int, on_step=None,
                                   cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_guarded_sync(
        accept_family_invite_sync, page, on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_on_step=on_step,
    )


async def run_remove_family_member(profile_id: int, member_email: str,
                                   password: str = "", totp_secret: str = "",
                                   on_step=None, cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_guarded_sync(
        remove_family_member_sync, page, member_email, password, totp_secret, on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_on_step=on_step,
    )


async def run_leave_family_group(profile_id: int, password: str = "",
                                 totp_secret: str = "", on_step=None,
                                 cancel_token=None) -> AutomationResult:
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    return await _run_guarded_sync(
        leave_family_group_sync, page, password, totp_secret, on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_on_step=on_step,
    )


async def run_oauth(profile_id: int, on_step=None, password: str = "", totp_secret: str = "",
                    cancel_token=None) -> AutomationResult:
    """在已登录浏览器中自动完成 OAuth 授权"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    from services.oauth import oauth_sync
    return await _run_guarded_sync(
        oauth_sync, page, on_step, password, totp_secret,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_on_step=on_step,
    )


async def run_phone_verify(profile_id: int, validation_url: str, on_step=None,
                           cancel_token=None) -> AutomationResult:
    """在已登录浏览器中自动完成手机号验证。"""
    page, err = _get_page_or_fail(profile_id)
    if err:
        return err
    from services.oauth import auto_phone_verify_sync
    result = await _run_guarded_sync(
        auto_phone_verify_sync, page, validation_url, on_step,
        cancel_token=cancel_token,
        guard_page=page,
        guard_profile_id=profile_id,
        guard_on_step=on_step,
    )
    if isinstance(result, AutomationResult):
        return result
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
    return await _run_guarded_sync(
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
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_on_step=on_step,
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
    return await _run_guarded_sync(
        close_payments_profile_sync,
        page,
        pwd,
        totp_secret,
        recovery_email=recovery_email,
        account_id=account_id,
        email=email,
        on_step=on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=pwd,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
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
    """开启管理号的 Share Google One with family；执行前先强制检查 Home address。"""
    if is_account_abandoned(account_id):
        return AutomationResult(
            success=False,
            message=ABANDONED_STOP_MESSAGE,
            step="account_abandoned",
            extra={"needs_manual": False},
            error_code=ErrorCode.ACCOUNT_ABANDONED,
        )
    try:
        page, effective_profile_id = await _get_or_launch_page(
            profile_id,
            account_id,
            cancel_token,
        )
    except CancelledError:
        raise
    except Exception as exc:
        return AutomationResult(
            success=False,
            message=str(exc),
            step="home_address_preflight_browser",
        )
    if page is None or effective_profile_id is None:
        return AutomationResult(success=False, message="浏览器未启动", step="init")
    return await _run_guarded_sync(
        enable_google_one_family_sharing_by_cookies,
        account_id,
        saved_cookies_json,
        effective_profile_id,
        email,
        password,
        totp_secret,
        recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
        page=page,
        guard_page=page,
        guard_profile_id=effective_profile_id,
        guard_email=email,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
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
    """执行家庭组发现；任何 cookies/RPC 读取前先强制检查 Home address。"""
    if is_account_abandoned(account_id):
        return FamilyDiscoverResult(
            success=False,
            message=ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": False},
        )
    try:
        page, effective_profile_id = await _get_or_launch_page(
            profile_id,
            account_id,
            cancel_token,
        )
    except CancelledError:
        raise
    except Exception as exc:
        return FamilyDiscoverResult(success=False, message=str(exc))
    if page is None or effective_profile_id is None:
        return FamilyDiscoverResult(success=False, message="浏览器未启动")
    return await _run_guarded_sync(
        discover_family_by_cookies,
        account_id,
        saved_cookies_json,
        effective_profile_id,
        email,
        password,
        totp_secret,
        recovery_email,
        cancel_token=cancel_token,
        guard_page=page,
        guard_profile_id=effective_profile_id,
        guard_email=email,
        guard_password=password,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_failure_adapter=_discover_gate_failure,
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
    return await _run_guarded_sync(
        change_password_sync,
        page,
        email,
        current_password,
        new_password,
        totp_secret,
        recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=current_password,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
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
    return await _run_guarded_sync(
        rebind_totp_sync,
        page,
        email,
        current_password,
        old_totp_secret,
        recovery_email,
        account_id,
        on_step=on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=current_password,
        guard_totp_secret=old_totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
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
    return await _run_guarded_sync(
        signout_other_devices_sync,
        page,
        email=email,
        current_password=current_password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
        on_step=on_step,
        cancel_token=cancel_token,
        guard_profile_id=profile_id,
        guard_email=email,
        guard_password=current_password,
        guard_totp_secret=totp_secret,
        guard_recovery_email=recovery_email,
        guard_on_step=on_step,
    )
