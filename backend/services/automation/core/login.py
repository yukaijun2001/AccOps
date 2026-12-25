"""登录相关的 sync 操作（DrissionPage 浏览器交互）。"""
from __future__ import annotations

import logging

from services.automation.types import (
    AutomationResult,
    CancelledError,
    ErrorCode,
    StepTracker,
    bind_cancel_token,
    check_active_cancel,
    get_active_cancel_token,
    register_page_cancel_hook,
)
from services.browser import browser_manager, login_sync, login_with_detail

logger = logging.getLogger(__name__)

_LOGIN_ERROR_CODE_MAP: dict[str, ErrorCode] = {
    "captcha_required": ErrorCode.CAPTCHA_REQUIRED,
    "manual_verification_required": ErrorCode.MANUAL_VERIFICATION_REQUIRED,
    "invalid_credentials": ErrorCode.INVALID_CREDENTIALS,
    "login_rejected": ErrorCode.LOGIN_REJECTED,
    "account_abandoned": ErrorCode.ACCOUNT_ABANDONED,
}


def auto_login_sync(page, email: str, password: str, totp_secret: str = "",
                    recovery_email: str = "", verification_url: str = "",
                    on_step=None, cancel_token=None) -> AutomationResult:
    """自动登录 Google 账号"""
    tracker = StepTracker("login", on_step)

    tracker.step("开始 Google 登录", "info", "accounts.google.com")
    if cancel_token:
        cancel_token.check()
    outcome = login_with_detail(
        page,
        email,
        password,
        totp_secret,
        recovery_email,
        on_step=tracker.step,
        cancel_token=cancel_token,
    )

    if outcome.success:
        return tracker.result(True, f"登录成功: {email}")

    error_code = _LOGIN_ERROR_CODE_MAP.get(outcome.error_code)
    extra = {
        "needs_manual": outcome.needs_manual,
        "current_url": outcome.url,
    }
    if outcome.error_code:
        extra["reason_code"] = outcome.error_code
    return tracker.result(
        False,
        outcome.reason or "AccOps 未确认 Google 登录成功，请打开远程桌面 (noVNC) 查看页面状态",
        step=outcome.step or "login",
        extra=extra,
        error_code=error_code,
    )


def auto_login_and_get_cookies(
    browser_profile_id: int,
    email: str,
    password: str,
    totp_secret: str = "",
    recovery_email: str = "",
    cancel_token=None,
) -> dict | None:
    """自动启动浏览器 → 登录 → 获取 cookies → 关闭浏览器

    注意: 强制关闭 headless 模式, Google 会检测并拦截 headless 登录。
    """
    import asyncio as _aio

    active_token = cancel_token if cancel_token is not None else get_active_cancel_token()
    check_active_cancel(active_token)
    already_running = browser_manager.is_running(browser_profile_id)

    if not already_running:
        try:
            from sqlalchemy.orm import joinedload

            from models.database import get_db_session
            from models.orm import BrowserProfile
            with get_db_session() as db:
                profile = (
                    db.query(BrowserProfile)
                    .options(joinedload(BrowserProfile.account))
                    .filter(BrowserProfile.id == browser_profile_id)
                    .first()
                )
                if not profile:
                    logger.warning(f"[auto-login] 找不到浏览器配置 profile_id={browser_profile_id}")
                    return None
                db.expunge_all()

            try:
                loop = _aio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop is not None:
                # 在运行中的 event loop 里, 用线程启动
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future = pool.submit(
                        lambda: _aio.run(
                            browser_manager.launch(
                                profile,
                                headless=False,
                                wait_timeout=120.0,
                                cancel_token=active_token,
                            )
                        )
                    )
                    future.result(timeout=150)
            else:
                _aio.run(
                    browser_manager.launch(
                        profile,
                        headless=False,
                        wait_timeout=120.0,
                        cancel_token=active_token,
                    )
                )

            logger.info(f"[auto-login] 浏览器已启动 profile_id={browser_profile_id}")
        except CancelledError:
            raise
        except Exception as e:
            check_active_cancel(active_token)
            logger.error(f"[auto-login] 启动浏览器失败: {e}")
            return None

    check_active_cancel(active_token)
    page = browser_manager.get_page(browser_profile_id)
    if not page:
        logger.error(f"[auto-login] 获取 page 失败 profile_id={browser_profile_id}")
        return None

    browser_manager.acquire_activity(browser_profile_id, action="login")
    unregister_page_hook = register_page_cancel_hook(page, active_token)
    try:
        with bind_cancel_token(active_token):
            ok = login_sync(
                page,
                email,
                password,
                totp_secret,
                recovery_email,
                cancel_token=active_token,
            )
        check_active_cancel(active_token)
        if not ok:
            logger.warning(f"[auto-login] 登录失败 email={email}")
            return None

        logger.info(f"[auto-login] 登录成功 email={email}")
        cookies = browser_manager.get_cookies(browser_profile_id)
        check_active_cancel(active_token)
        if not cookies:
            logger.warning("[auto-login] 登录成功但获取 cookies 为空")
            return None

        logger.info(f"[auto-login] 获取到 {len(cookies)} 个 cookies")
        return cookies
    except CancelledError:
        raise
    except Exception as e:
        check_active_cancel(active_token)
        logger.error(f"[auto-login] 登录异常: {e}")
        return None
    finally:
        unregister_page_hook()
        browser_manager.release_activity(browser_profile_id)
        if not already_running:
            try:
                if browser_manager.is_running(browser_profile_id):
                    try:
                        loop = _aio.get_running_loop()
                    except RuntimeError:
                        loop = None

                    if loop is not None:
                        import concurrent.futures
                        with concurrent.futures.ThreadPoolExecutor() as pool:
                            def _stop_auto_launched():
                                try:
                                    _aio.run(
                                        browser_manager.stop(
                                            browser_profile_id,
                                            clear_account_job=False,
                                        )
                                    )
                                except TypeError:
                                    _aio.run(browser_manager.stop(browser_profile_id))

                            future = pool.submit(_stop_auto_launched)
                            future.result(timeout=15)
                    else:
                        try:
                            _aio.run(
                                browser_manager.stop(
                                    browser_profile_id,
                                    clear_account_job=False,
                                )
                            )
                        except TypeError:
                            _aio.run(browser_manager.stop(browser_profile_id))
                    logger.info(f"[auto-login] 浏览器已关闭 profile_id={browser_profile_id}")
            except Exception as e:
                logger.warning(f"[auto-login] 关闭浏览器失败: {e}")
