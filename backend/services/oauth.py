"""Google OAuth 自动化服务 - 使用已登录浏览器自动完成 OAuth 授权

流程:
  1. 构建 OAuth 授权 URL (antigravity 的 client_id + scopes)
  2. 用已登录的 DrissionPage 浏览器打开 URL → 自动同意授权
  3. 处理可能的 2FA 验证 / 密码重验证
  4. 从回调 URL 中提取 authorization code
  5. 用 code 换取 access_token + refresh_token
  6. 获取 project_id (via loadCodeAssist)
  7. 生成认证 JSON
"""

import logging
import secrets
import time
from datetime import UTC, datetime, timedelta

from core.constants import (
    SEL_PHONE_CODE_INPUT,
    SEL_PHONE_NUMBER_INPUT,
    SEL_PHONE_VERIFY_NEXT,
    SMS_POLL_INTERVAL,
    SMS_WAIT_TIMEOUT,
)
from services.account_abandoned import (
    ABANDONED_STOP_MESSAGE,
    is_google_account_abandoned,
)
from services.auth_steps import selection_without_authenticator
from services.cancellation import (
    CancelledError,
    check_active_cancel,
    sleep_active_cancel,
)
from services.oauth_support import (
    build_auth_url,
    check_for_code,
    check_for_error,
    exchange_code_for_tokens,
    fetch_project_id,
    handle_password,
    handle_switchable_challenge,
    handle_totp,
    is_password_page,
    is_selection_challenge_url,
    is_switchable_challenge_page,
    is_totp_page,
    probe_api,
    try_click_consent_buttons,
)
from services.page_wait import (
    is_refresh_error,
    safe_click,
    safe_ele,
    safe_input,
    safe_navigate,
    safe_url,
    safe_url_for_log,
    wait_page_stable,
)

logger = logging.getLogger(__name__)

# 手机号输入框选择器 (按优先级排列, 用于 auto_phone_verify_sync)
_PHONE_INPUT_SELECTORS = (
    SEL_PHONE_NUMBER_INPUT,        # #phoneNumberId
    "input[type='tel']",
    "input[name='phoneNumber']",
    "input[autocomplete='tel']",
)


def _find_phone_input(page, timeout: int = 8):
    """遍历选择器列表查找手机号输入框, 返回第一个匹配或 None。

    主选择器使用完整 timeout, 后续选择器缩短为 2s 避免空等。
    """
    for i, sel in enumerate(_PHONE_INPUT_SELECTORS):
        t = timeout if i == 0 else min(timeout, 2)
        el = safe_ele(page, sel, timeout=t)
        if el:
            return el
    return None


# ── 浏览器自动 OAuth (核心) ─────────────────────────────


def oauth_sync(page, on_step=None, password: str = "", totp_secret: str = "",
               cancel_token=None):
    """用已登录的浏览器自动完成 OAuth 授权流程

    Args:
        page: DrissionPage 的 WebPage 实例 (已登录 Google)
        on_step: 步骤回调函数
        password: 账号密码 (用于密码重验证)
        totp_secret: TOTP 密钥 (用于 2FA 验证)

    Returns:
        AutomationResult
    """
    from services.automation import ErrorCode, StepTracker

    tracker = StepTracker("oauth", on_step)

    try:
        try:
            initial_url = safe_url(page)
        except CancelledError:
            raise
        except Exception:
            initial_url = ""
        if is_google_account_abandoned(initial_url):
            return tracker.result(
                False,
                ABANDONED_STOP_MESSAGE,
                step="abandoned",
                extra={"needs_manual": False},
                error_code=ErrorCode.ACCOUNT_ABANDONED,
            )

        # Step 0: 年龄认证检测 (可通过设置关闭)
        from services.runtime_config import get_bool
        age_verify_enabled = get_bool("age_verify_enabled")

        if not age_verify_enabled:
            tracker.step("年龄认证", "skip", "已在设置中关闭")
        else:
            from services.age_verification import check_and_verify_age
            tracker.step("年龄认证检测", "info")
            age_result = check_and_verify_age(page, on_step)
            if age_result.get("status") == "verified":
                tracker.step("年龄认证", "ok", age_result.get("message", "已通过"))
            elif not age_result.get("success"):
                tracker.step("年龄认证", "fail", age_result.get("message", ""))
                return tracker.result(False, age_result.get("message", "年龄认证失败"), step="age_verify")
            else:
                tracker.step("年龄认证", "skip", age_result.get("message", ""))

        # Step 1: 构建 OAuth URL
        state = secrets.token_urlsafe(32)
        auth_url = build_auth_url(state)
        tracker.step("构建 OAuth URL", "ok")

        # Step 2: 浏览器打开 OAuth URL
        tracker.step("打开授权页面", "info", "导航到 Google OAuth...")
        safe_navigate(page, auth_url, min_wait=2.0)

        # Step 3: 处理授权页面循环
        # 可能遇到: 选择账号 → 密码验证 → 2FA 验证 → 同意授权 → 回调
        tracker.step("处理授权", "info", "检查授权页面...")
        max_wait = 60  # 增加等待时间, 因为可能需要 2FA
        code = None
        password_handled = False
        totp_handled = False
        switch_attempts = 0

        for tick in range(max_wait):
            if cancel_token:
                cancel_token.check()
            else:
                check_active_cancel()

            try:
                current_url = safe_url(page)
            except CancelledError:
                raise
            except Exception as e:
                if is_refresh_error(e):
                    logger.debug("OAuth loop: URL fetch interrupted by refresh at tick=%d", tick)
                    wait_page_stable(page, timeout=5)
                    continue
                raise

            if is_google_account_abandoned(current_url):
                return tracker.result(
                    False,
                    ABANDONED_STOP_MESSAGE,
                    step="abandoned",
                    extra={"needs_manual": False},
                    error_code=ErrorCode.ACCOUNT_ABANDONED,
                )
            if selection_without_authenticator(
                page,
                current_url,
                expanded=switch_attempts >= 3,
            ):
                return tracker.result(
                    False,
                    ABANDONED_STOP_MESSAGE,
                    step="abandoned",
                    extra={"needs_manual": False},
                    error_code=ErrorCode.ACCOUNT_ABANDONED,
                )

            # 1) 检查是否已经回调 (拿到 code)
            code = check_for_code(current_url)
            if code:
                break

            # 2) 检查是否有 error
            error = check_for_error(current_url)
            if error:
                return tracker.result(False, f"授权被拒绝: {error}", step="auth")

            _step = "account_selection"
            try:
                # 3) 如果页面要求选择账号, 点击当前账号
                _step = "account_selection"
                if "accountchooser" in current_url or "selectaccount" in current_url:
                    account_clicked = False
                    # 策略1: data-identifier 属性 (Google v2)
                    account_btn = safe_ele(page, "@data-identifier", timeout=1)
                    if account_btn:
                        account_clicked = safe_click(account_btn, page=page)
                    # 策略2: data-email 属性 (Google v3)
                    if not account_clicked:
                        account_btn = safe_ele(page, "@data-email", timeout=0.5)
                        if account_btn:
                            account_clicked = safe_click(account_btn, page=page)
                    # 策略3: 账号列表项 (li[role] 或包含邮箱的可点击元素)
                    if not account_clicked:
                        account_btn = (
                            safe_ele(page, 'li[data-authuser]', timeout=0.5)
                            or safe_ele(page, 'div[data-authuser]', timeout=0.5)
                            or safe_ele(page, 'text:@gmail.com', timeout=0.5)
                        )
                        if account_btn:
                            account_clicked = safe_click(account_btn, page=page)
                    if account_clicked:
                        tracker.step("选择账号", "ok")
                        wait_page_stable(page, timeout=8)
                        continue

                # 4) 密码重验证页面
                _step = "password_reauth"
                if not password_handled and is_password_page(page):
                    if not password:
                        return tracker.result(False, "需要密码重验证但账号无密码", step="password")
                    if handle_password(page, password, tracker):
                        password_handled = True
                        continue
                    else:
                        return tracker.result(False, "密码验证失败", step="password")

                # 5) 非 TOTP 二验自动切 2FA / 验证方式选择 / TOTP 验证页面
                _step = "totp_verify"
                if (
                    not totp_handled
                    and totp_secret
                    and (is_switchable_challenge_page(page) or is_selection_challenge_url(current_url))
                    and switch_attempts < 3
                ):
                    action = handle_switchable_challenge(page, totp_secret, tracker)
                    if action == "totp_submitted":
                        totp_handled = True
                        continue
                    if action in {"selected_authenticator", "clicked_try_another_way"}:
                        switch_attempts += 1
                        continue
                    if is_selection_challenge_url(current_url):
                        # 选择页上未能识别/点击到入口时，也让循环推进到下一轮；
                        # 连续几次后 expanded=True 会复核当前页面并快速判废弃，
                        # 避免在不可能完成的验证方式页空等 60 秒。
                        switch_attempts += 1
                        continue

                if not totp_handled and is_totp_page(page):
                    if handle_totp(page, totp_secret, tracker):
                        totp_handled = True
                        continue
                    else:
                        return tracker.result(False, "2FA 验证失败", step="totp")

                # 6) 尝试点击 OAuth 同意按钮
                _step = "consent_click"
                if try_click_consent_buttons(page):
                    tracker.step("点击授权按钮", "ok")
                    wait_page_stable(page, timeout=8)
                    continue

                # 7) 检查是否有 "Check your phone" 类型的等待提示 (Google Prompt)
                _step = "challenge_wait"
                if "challenge" in current_url and not is_password_page(page) and not is_totp_page(page):
                    if tick % 5 == 0:
                        tracker.step("等待验证", "info", f"请在手机上确认或等待... ({tick}s)")

            except CancelledError:
                raise
            except Exception as e:
                if is_refresh_error(e):
                    logger.debug("OAuth: refresh error during '%s' (tick=%d): %s", _step, tick, e)
                    wait_page_stable(page, timeout=5)
                    continue
                raise

            sleep_active_cancel(1, cancel_token)

        if not code:
            # 最后一次检查 URL
            final_url = safe_url(page)
            if is_google_account_abandoned(final_url) or selection_without_authenticator(
                page,
                final_url,
                expanded=True,
            ):
                return tracker.result(
                    False,
                    ABANDONED_STOP_MESSAGE,
                    step="abandoned",
                    extra={"needs_manual": False},
                    error_code=ErrorCode.ACCOUNT_ABANDONED,
                )
            code = check_for_code(final_url)
            if not code:
                return tracker.result(False, f"授权超时, 未获取到 code. URL: {final_url[:100]}", step="auth")

        tracker.step("获取授权码", "ok", f"code: {code[:20]}...")

        # Step 4: 交换 token
        tracker.step("交换 Token", "info", "用 code 换取 access_token...")
        token_resp = exchange_code_for_tokens(code)
        access_token = token_resp.get("access_token", "")
        refresh_token = token_resp.get("refresh_token", "")
        expires_in = token_resp.get("expires_in", 3599)

        if not access_token:
            return tracker.result(False, "Token 交换返回空 access_token", step="token")
        tracker.step("Token 获取成功", "ok")

        # Step 5: 获取 project_id
        tracker.step("获取 Project ID", "info", "调用 loadCodeAssist...")
        project_id = ""
        try:
            project_id = fetch_project_id(access_token)
            if project_id:
                tracker.step("Project ID", "ok", project_id)
            else:
                tracker.step("Project ID", "skip", "未获取到, 不影响使用")
        except CancelledError:
            raise
        except Exception as e:
            check_active_cancel(cancel_token)
            tracker.step("Project ID", "skip", f"获取失败: {e}")

        # Step 6: 构建认证 JSON
        now = datetime.now(UTC)
        credential = {
            "type": "antigravity",
            "access_token": access_token,
            "refresh_token": refresh_token,
            "expires_in": expires_in,
            "timestamp": int(now.timestamp() * 1000),
            "expired": (now + timedelta(seconds=expires_in)).isoformat(),
        }
        if project_id:
            credential["project_id"] = project_id

        tracker.step("认证文件生成", "ok")

        # Step 7: 探测 API 可用性
        tracker.step("API 探测", "info", "发送测试请求...")
        try:
            api_ok, api_msg, validation_url = probe_api(access_token, project_id)
            if api_ok:
                tracker.step("API 探测", "ok", "API 可用")
            else:
                tracker.step("API 探测", "fail", api_msg)
                if validation_url:
                    tracker.step("验证链接", "info", validation_url)
                    credential["validation_url"] = validation_url

                    # Step 8: 自动手机号验证
                    tracker.step("自动接码验证", "info", "开始自动验证...")
                    verify_result = auto_phone_verify_sync(page, validation_url, on_step, cancel_token=cancel_token)
                    verify_ok = verify_result.success if hasattr(verify_result, "success") else verify_result.get("success", False)
                    verify_msg = verify_result.message if hasattr(verify_result, "message") else verify_result.get("message", "")
                    verify_error_code = (
                        verify_result.error_code
                        if hasattr(verify_result, "error_code")
                        else verify_result.get("error_code")
                        if hasattr(verify_result, "get")
                        else None
                    )
                    if str(verify_error_code or "") in {
                        ErrorCode.ACCOUNT_ABANDONED.value,
                        str(ErrorCode.ACCOUNT_ABANDONED),
                    }:
                        tracker.step("自动接码验证", "fail", verify_msg or ABANDONED_STOP_MESSAGE)
                        return tracker.result(
                            False,
                            ABANDONED_STOP_MESSAGE,
                            step="abandoned",
                            extra={"needs_manual": False},
                            error_code=ErrorCode.ACCOUNT_ABANDONED,
                        )
                    if verify_ok:
                        tracker.step("自动接码验证", "ok", verify_msg)
                        credential.pop("validation_url", None)
                        # 保存最终页面信息
                        credential["verify_final_url"] = safe_url(page)
                        try:
                            page.get_screenshot(".verification_final.png")
                        except CancelledError:
                            raise
                        except Exception:
                            pass
                    else:
                        tracker.step("自动接码验证", "fail", verify_msg or "验证失败")
        except CancelledError:
            raise
        except Exception as e:
            check_active_cancel(cancel_token)
            tracker.step("API 探测", "skip", f"探测异常: {e}")

        return tracker.result(True, "OAuth 认证成功", extra={"credential": credential})

    except CancelledError:
        raise
    except Exception as e:
        check_active_cancel(cancel_token)
        return tracker.result(False, f"OAuth 异常: {e}", step="error")


# ── 自动手机号验证 ─────────────────────────────────────

def auto_phone_verify_sync(page, validation_url: str, on_step=None, cancel_token=None) -> dict:
    """用已登录浏览器自动完成 Google 手机号验证

    流程:
    1. 打开 validation_url → 选择 "Verify your phone number"
    2. 从接码平台购买号码
    3. 输入手机号 → 点 Next
    4. 轮询等待验证码
    5. 输入验证码 → 完成

    Args:
        page: DrissionPage WebPage 实例 (已登录)
        validation_url: Google 验证链接
        on_step: 步骤回调

    Returns:
        {"success": bool, "message": str}
    """
    from models.database import get_db_session
    from models.orm import Config, SmsProvider
    from services.automation import ErrorCode, StepTracker
    from services.sms_api import create_provider

    tracker = StepTracker("phone_verify", on_step)

    sms_api = None
    activation_id = None
    sms_finished = False

    def _cancel_activation():
        nonlocal activation_id
        if sms_api is None or not activation_id or sms_finished:
            activation_id = None
            return
        current_activation_id = activation_id
        activation_id = None
        try:
            sms_api.cancel(current_activation_id)
        except Exception as exc:
            logger.warning("取消废弃号接码订单 %s 失败: %s", current_activation_id, exc)

    def _finish_activation():
        nonlocal activation_id, sms_finished
        sms_api.finish(activation_id)
        sms_finished = True
        activation_id = None

    def _abandoned_result():
        _cancel_activation()
        return tracker.result(
            False,
            ABANDONED_STOP_MESSAGE,
            step="abandoned",
            extra={"needs_manual": False},
            error_code=ErrorCode.ACCOUNT_ABANDONED,
        )

    try:
        if is_google_account_abandoned(safe_url(page)):
            return _abandoned_result()

        # Step 1: 获取接码提供商
        tracker.step("获取接码配置", "info")
        with get_db_session() as db:
            # 读取默认提供商
            row = db.query(Config).filter(Config.key == "default_sms_provider_id").first()
            provider = None
            if row:
                provider = db.query(SmsProvider).filter(SmsProvider.id == int(row.value)).first()
            if not provider:
                provider = db.query(SmsProvider).first()
            if not provider or not provider.api_key:
                return tracker.result(False, "未配置接码提供商", step="sms_config")

            sms_api = create_provider(provider.provider_type, provider.api_key)
            service = provider.default_service or "go"
            country = provider.default_country or 2
            tracker.step("接码配置", "ok", f"{provider.name} | 服务={service} 国家={country}")

        # Step 2: 打开验证页面
        if cancel_token:
            cancel_token.check()
        tracker.step("打开验证页面", "info")
        safe_navigate(page, validation_url, min_wait=3.0)
        if is_google_account_abandoned(safe_url(page)):
            return _abandoned_result()

        # Step 3: 选择 "Verify your phone number"
        if "uplevelingstep/selection" in safe_url(page):
            tracker.step("选择验证方式", "info", "选择手机号验证")
            phone_option = None
            for sel in ["text:Verify your phone number", "text:验证您的电话号码", "text:phone number"]:
                phone_option = safe_ele(page, sel, timeout=3)
                if phone_option:
                    break
            if not phone_option:
                return tracker.result(False, "未找到手机验证选项", step="select_method")
            safe_click(phone_option, page=page)
            wait_page_stable(page, timeout=10)
            if is_google_account_abandoned(safe_url(page)):
                return _abandoned_result()
            tracker.step("选择验证方式", "ok")

        # Step 4: 购买号码
        if cancel_token:
            cancel_token.check()
        tracker.step("购买号码", "info", f"服务={service} 国家={country}")
        ok, number_data = sms_api.get_number(service=service, country=country)
        if not ok:
            return tracker.result(False, f"购买号码失败: {number_data}", step="buy_number")

        activation_id = number_data["activation_id"]
        phone_number = number_data["phone_number"]
        tracker.step("号码已购买", "ok", phone_number)

        # Step 5: 输入手机号
        tracker.step("输入手机号", "info", phone_number)

        # 查找手机号输入框 (多选择器回退, 加长等待)
        phone_input = _find_phone_input(page, timeout=8)
        if not phone_input:
            # 可能页面还在过渡, 等待后再试一次
            logger.warning("首次未找到手机号输入框, 当前 URL: %s", safe_url_for_log(page))
            wait_page_stable(page, timeout=10)
            phone_input = _find_phone_input(page, timeout=5)
        if not phone_input:
            _cancel_activation()
            return tracker.result(False, f"找不到手机号输入框, URL: {safe_url_for_log(page)}", step="phone_input")

        # 输入带+号的完整号码, Google 会自动切换国家
        phone_with_plus = f"+{phone_number}" if not phone_number.startswith("+") else phone_number
        safe_input(phone_input, phone_with_plus, page=page, clear_first=True)
        sleep_active_cancel(1, cancel_token)

        # 点 Next
        next_btn = (
            safe_ele(page, "text:Next", timeout=3)
            or safe_ele(page, "text:下一步", timeout=2)
            or safe_ele(page, "#next", timeout=2)
            or safe_ele(page, "text:Send", timeout=2)
        )
        if next_btn:
            safe_click(next_btn, page=page)
            wait_page_stable(page, timeout=10)
            if is_google_account_abandoned(safe_url(page)):
                return _abandoned_result()
        tracker.step("已发送验证码", "ok")

        # 检查是否有错误 (号码无效等)
        error_ele = (
            safe_ele(page, "text:This phone number cannot be used", timeout=2)
            or safe_ele(page, "text:didn't recognize", timeout=1)
            or safe_ele(page, "text:无法使用此电话号码", timeout=1)
        )
        if error_ele:
            _cancel_activation()
            return tracker.result(False, f"号码被拒绝: {phone_number}", step="phone_rejected")

        # Step 6: 等待验证码
        if cancel_token:
            cancel_token.check()
        tracker.step("等待验证码", "info", f"轮询中 (activation={activation_id})")
        deadline = time.monotonic() + SMS_WAIT_TIMEOUT
        code_ok = False
        code = ""
        sms_text = ""
        while time.monotonic() < deadline:
            if is_google_account_abandoned(safe_url(page)):
                return _abandoned_result()

            status, info = sms_api.get_status(activation_id)
            if status.startswith("RECEIVED:"):
                code = status.split(":", 1)[1]
                sms_text = info or code
                code_ok = True
                break
            if status == "CANCEL":
                sms_text = info or "已取消"
                break
            if status.startswith("ERROR:"):
                sms_text = info or status
                break

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            sleep_active_cancel(min(SMS_POLL_INTERVAL, remaining), cancel_token)

        if is_google_account_abandoned(safe_url(page)):
            return _abandoned_result()
        if not code_ok:
            _cancel_activation()
            sms_text = sms_text or "等待验证码超时"
            return tracker.result(False, f"未收到验证码: {sms_text}", step="wait_code")
        tracker.step("收到验证码", "ok", code)

        # Step 7: 输入验证码
        if cancel_token:
            cancel_token.check()
        tracker.step("输入验证码", "info", code)

        # 查找验证码输入框 (Google 用 #idvAnyPhonePin)
        code_input = (
            safe_ele(page, SEL_PHONE_CODE_INPUT, timeout=5)
            or safe_ele(page, "#code", timeout=3)
            or safe_ele(page, "input[type='tel']", timeout=3)
        )
        if not code_input:
            _finish_activation()
            return tracker.result(False, "找不到验证码输入框", step="code_input")

        # 输入框预填了 "G-", 只需输入纯数字验证码
        safe_input(code_input, code, page=page, clear_first=True)
        sleep_active_cancel(1, cancel_token)

        # 点确认 (Google 用 #idvanyphoneverifyNext)
        verify_btn = (
            safe_ele(page, SEL_PHONE_VERIFY_NEXT, timeout=3)
            or safe_ele(page, "text:Next", timeout=2)
            or safe_ele(page, "text:Verify", timeout=2)
            or safe_ele(page, "text:下一步", timeout=2)
        )
        if verify_btn:
            safe_click(verify_btn, page=page)
            wait_page_stable(page, timeout=10)
            if is_google_account_abandoned(safe_url(page)):
                return _abandoned_result()

        # Step 8: 完成激活
        _finish_activation()
        tracker.step("验证完成", "ok")

        # 检查是否成功 (页面跳转到成功页)
        current_url = safe_url(page)
        if is_google_account_abandoned(current_url):
            return _abandoned_result()
        if "auth_success" in current_url or "gemini-code-assist" in current_url or "myaccount" in current_url:
            return tracker.result(True, "手机号验证成功")

        # 可能还在验证页面, 检查是否有错误
        error_ele2 = safe_ele(page, "text:Wrong code", timeout=2) or safe_ele(page, "text:验证码错误", timeout=1)
        if error_ele2:
            return tracker.result(False, "验证码错误", step="wrong_code")

        # 不确定是否成功, 返回当前 URL
        return tracker.result(True, f"验证流程已完成, URL: {current_url[:80]}")

    except CancelledError:
        _cancel_activation()
        raise
    except Exception as e:
        _cancel_activation()
        check_active_cancel(cancel_token)
        return tracker.result(False, f"自动验证异常: {e}", step="error")
