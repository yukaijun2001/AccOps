"""浏览器管理服务 - 使用 DrissionPage 实现登录与 rapt 获取

职责:
  1. 管理浏览器实例生命周期 (启动/停止)
  2. 登录 Google 账号 → 提取 cookies
  3. 导航到敏感页面 → 密码/TOTP 重验证 → 获取 rapt token
"""

import asyncio
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from DrissionPage import ChromiumOptions, WebPage

import platform_paths
from core.constants import (
    BROWSER_PORT_MAX,
    BROWSER_PORT_MIN,
    SEL_EMAIL_INPUT,
    SEL_EMAIL_NEXT,
    SEL_PASSWORD_INPUT,
)
from core.parsing import with_google_hl
from services.account_abandoned import (
    ABANDONED_STOP_MESSAGE,
    GoogleAccountAbandonedError,
    is_google_account_abandoned,
)
from services.auth_steps import (
    click_try_another_way,
    enter_password,
    enter_totp,
    is_selection_challenge_url,
    is_switchable_challenge_url,
    is_totp_input_page,
    select_authenticator_option,
    selection_without_authenticator,
    switch_challenge_to_totp,
    text_indicates_selection_without_authenticator,
)
from services.cancellation import (
    CancelledError,
    check_active_cancel,
    sleep_active_cancel,
)
from services.guide_form import (
    GuideFormError,
    clear_guide_form_runtime,
)
from services.guide_form import (
    submit_guide_form as submit_browser_guide_form,
)
from services.page_inspector import (
    fetch_cdp_tabs,
    inspect_browser_instance,
    select_primary_tab,
)
from services.page_wait import (
    is_disconnected_error,
    is_page_tab_dead,
    safe_click,
    safe_ele,
    safe_input,
    safe_navigate,
    safe_url,
    wait_page_stable,
)
from services.recaptcha_solver import solve_recaptcha_if_enabled
from services.system_resources import (
    CHROMIUM_OOM_SCORE_ADJ,
    get_memory_snapshot,
    get_process_tree_rss_bytes,
    is_pid_alive,
    list_process_tree_pids,
    reap_child_pid,
    set_process_tree_oom_score_adj,
    terminate_process_tree,
)

logger = logging.getLogger(__name__)

# 浏览器用户数据根目录
PROFILES_DIR = platform_paths.browser_profiles_dir(
    Path(__file__).resolve().parent.parent / ".browser_profiles"
)
# 自动化调试日志与截图目录
AUTOMATION_LOGS_DIR = platform_paths.automation_logs_dir(
    Path(__file__).resolve().parent.parent / ".automation_logs"
)

# 孤儿目录冷静期（秒）：避免新建未落库或刚启动的 Profile 被误判
ORPHAN_GRACE_SECONDS = 600.0
# 自动化日志默认保留天数
LOG_RETENTION_DAYS = 7
# 浏览器停止后延迟清理缓存的等待时间（秒，待进程释放文件锁）
POST_STOP_CLEAN_DELAY_SECONDS = 1.5
# 浏览器优雅退出 page.quit() 超时时间（秒），超时后兜底强杀进程树
PAGE_QUIT_TIMEOUT_SECONDS = 5.0

_DOCKER_WEBGL_ARGS = (
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--enable-webgl",
    "--ignore-gpu-blocklist",
)

# 不影响反爬指纹的后台降载参数（减少组件自动更新与无关后台网络消耗）
_LOW_OVERHEAD_ARGS = (
    "--disable-component-update",
    "--disable-background-networking",
    "--no-first-run",
    "--metrics-recording-only",
)

BrowserInstanceState = Literal["idle", "busy", "waiting_manual"]

# 空闲实例老化回收阈值（仅在空闲时触发，不打断运行中的任务）
BROWSER_AGED_MAX_TASKS = 20
BROWSER_AGED_MAX_LIFETIME_SECONDS = 3600.0
# 正常内存水位下，RSS/老化回收前至少等待的空闲冷静期（秒），避免刚结束登录就被立即回收打断后续操作
BROWSER_RECLAIM_MIN_IDLE_SECONDS = 60.0


class BrowserPoolFullError(RuntimeError):
    """浏览器并发池已满或容器内存达到临界水位时抛出。"""

    def __init__(self, message: str, *, error_code: str = "browser_pool_full") -> None:
        super().__init__(message)
        self.error_code = error_code

# Google 已知非人机验证 challenge 路径（HTML 中常携带 recaptcha enterprise 脚本，不能仅凭 script URL 误判为人机验证）
_KNOWN_NON_CAPTCHA_CHALLENGES = (
    "challenge/dp",
    "challenge/az",
    "challenge/totp",
    "challenge/ootp",
    "challenge/selection",
    "challenge/choose",
    "challenge/pk",
    "challenge/sk",
    "challenge/iap",
    "challenge/ipp",
    "challenge/sms",
    "challenge/bc",
    "challenge/kpe",
    "challenge/kpp",
    "challenge/ipe",
    "challenge/pwd",
)


@dataclass
class LoginOutcome:
    """Google 登录结果及诊断详情。"""

    success: bool
    reason: str
    error_code: str = ""
    step: str = "login"
    url: str = ""
    needs_manual: bool = False


def _email_identity_candidates(email: str) -> set[str]:
    """生成邮箱等价匹配集合（兼容 Gmail 点号与 googlemail.com）。"""
    raw_target = (email or "").strip().casefold()
    candidates = {raw_target} if raw_target else set()
    local, separator, domain = raw_target.rpartition("@")
    if separator and domain in {"gmail.com", "googlemail.com"}:
        compact = local.replace(".", "")
        candidates.update({
            f"{compact}@gmail.com",
            f"{compact}@googlemail.com",
        })
    return candidates


def _sanitize_url_for_display(url: str) -> str:
    """仅保留 scheme://host/path，避免把 TL/dsh 等敏感参数展示给前端。"""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.scheme and parts.netloc:
            return f"{parts.scheme}://{parts.netloc}{parts.path}"
    except Exception:
        pass
    return raw.split("?", 1)[0]


def _url_host_path(url: str) -> tuple[str, str]:
    """返回规范化后的真实 host/path，避免 query 参数里的 URL 污染域名判断。"""
    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return "", ""
    host = (parts.hostname or "").casefold().rstrip(".")
    path = (parts.path or "").casefold()
    return host, path


def _is_google_host(host: str) -> bool:
    return host == "google.com" or host.endswith(".google.com")


def _is_accounts_google_url(url: str) -> bool:
    host, _ = _url_host_path(url)
    return host == "accounts.google.com"


def _is_myaccount_google_url(url: str) -> bool:
    host, _ = _url_host_path(url)
    return host == "myaccount.google.com" or host.endswith(".myaccount.google.com")


def _is_account_chooser_url(url: str) -> bool:
    host, path = _url_host_path(url)
    return host == "accounts.google.com" and "/accountchooser" in path


def _is_google_identifier_url(url: str) -> bool:
    host, path = _url_host_path(url)
    if host != "accounts.google.com":
        return False
    return (
        "/identifier" in path
        or path.rstrip("/").endswith("/signin")
        or "/servicelogin" in path
    )


def _parse_xvfb_resolution(spec: str | None) -> tuple[int, int]:
    """从 WxHxD（如 1440x900x24）解析 Xvfb 分辨率，失败回退 1440x900。"""
    text = (spec or "").strip().lower()
    parts = text.split("x")
    if len(parts) >= 2:
        try:
            width = int(parts[0])
            height = int(parts[1])
            if width >= 640 and height >= 480:
                return width, height
        except ValueError:
            pass
    return 1440, 900


# 桌面端随安装包分发的 fingerprint-chromium 内核支持 --fingerprint-platform 取值：
# windows / macos / linux。这里把 BrowserProfile.os_type 归一化到内核认识的名字。
_FINGERPRINT_PLATFORMS = {
    "windows": "windows",
    "win": "windows",
    "win32": "windows",
    "macos": "macos",
    "mac": "macos",
    "darwin": "macos",
    "linux": "linux",
    "linux2": "linux",
}


def _fingerprint_kernel_enabled() -> bool:
    """是否使用随桌面安装包分发的指纹内核（由桌面端注入环境变量）。"""
    return os.environ.get("ACCOPS_CHROMIUM_FINGERPRINT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def fingerprint_seed_for_profile(profile) -> int | None:
    """按 BrowserProfile.id 生成稳定的 32 位指纹种子。

    同一账号配置每次启动得到相同指纹；不同账号配置种子不同，指纹彼此隔离。
    """
    profile_id = getattr(profile, "id", None)
    if profile_id is None:
        return None
    digest = zlib.crc32(f"accops-browser-profile:{profile_id}".encode())
    return (digest % 2_000_000_000) + 1


def _fingerprint_platform_for_profile(profile, host_platform: str | None = None) -> str:
    os_type = (getattr(profile, "os_type", "") or "").strip().lower()
    mapped = _FINGERPRINT_PLATFORMS.get(os_type)
    if mapped:
        return mapped
    host_key = (host_platform or sys.platform or "").strip().lower()
    return _FINGERPRINT_PLATFORMS.get(host_key, "macos")


def build_chromium_options(
    port: int,
    data_dir: Path | str,
    profile=None,
    *,
    headless: bool = False,
    in_docker: bool | None = None,
    xvfb_screen: str | None = None,
) -> ChromiumOptions:
    """构建 DrissionPage 的 ChromiumOptions（含容器指纹优化与 profile 配置应用）。"""
    is_docker = (os.environ.get("ACCOPS_DOCKER") == "1") if in_docker is None else in_docker
    language = (getattr(profile, "language", "") or "en-US").strip() or "en-US"
    user_agent = (getattr(profile, "user_agent", "") or "").strip()
    webrtc_disabled = getattr(profile, "webrtc_disabled", True)
    if webrtc_disabled is None:
        webrtc_disabled = True

    req_width = getattr(profile, "screen_width", None) or 1440
    req_height = getattr(profile, "screen_height", None) or 900
    if is_docker:
        xvfb_w, xvfb_h = _parse_xvfb_resolution(
            xvfb_screen if xvfb_screen is not None else os.environ.get("ACCOPS_XVFB_SCREEN")
        )
        win_width = max(800, min(int(req_width), xvfb_w))
        win_height = max(600, min(int(req_height), xvfb_h))
    else:
        win_width = max(800, int(req_width))
        win_height = max(600, int(req_height))

    co = ChromiumOptions()
    co.set_address(f"127.0.0.1:{port}")
    co.set_user_data_path(str(data_dir))
    configured_browser = os.environ.get("ACCOPS_CHROMIUM_BINARY", "").strip()
    if configured_browser and Path(configured_browser).is_file():
        co.set_browser_path(configured_browser)
    co.set_argument("--lang", language)
    co.set_argument("--accept-lang", language)
    co.set_argument("--disable-blink-features=AutomationControlled")
    co.set_argument(f"--window-size={win_width},{win_height}")
    co.set_argument("--window-position=0,0")
    # 关闭 Chrome 自带的「登录 Chrome」(DICE 账号一致性)。
    # Google 登录响应可能带 no_authorization_code（OAuth outage in Dice），
    # Chrome 端因此拿不到 refresh token、被判定为「未登录 Chrome」；下次启动时
    # AccountReconcilor 会把网页端 Google 会话登出（SID 等 cookie 被置为 EXPIRED），
    # 导致「改密码后再改 2FA / 登出设备」每次都要重新登录。
    # 关闭后只保留网页登录态，可跨浏览器重启复用，一次登录即可。
    co.set_argument("--allow-browser-signin=false")
    for arg in _LOW_OVERHEAD_ARGS:
        co.set_argument(arg)

    if user_agent:
        co.set_argument(f"--user-agent={user_agent}")

    if webrtc_disabled:
        co.set_argument("--webrtc-ip-handling-policy=disable_non_proxied_udp")
        co.set_argument("--force-webrtc-ip-handling-policy")

    if _fingerprint_kernel_enabled():
        # 随桌面安装包分发的 fingerprint-chromium 指纹内核：
        #   --fingerprint=<种子>  启用按种子稳定生成的 canvas / clientRects / audio /
        #                         WebGL / 字体等指纹（同一 profile 每次启动保持一致）
        #   --fingerprint-brand / --fingerprint-platform  让 UA / Client Hints / 平台与
        #                         BrowserProfile 设置一致
        #   --timezone            首帧起就使用 profile 时区，避免导航前泄露宿主时区
        seed = fingerprint_seed_for_profile(profile)
        if seed is not None:
            co.set_argument(f"--fingerprint={seed}")
        co.set_argument("--fingerprint-brand=Chrome")
        co.set_argument(f"--fingerprint-platform={_fingerprint_platform_for_profile(profile)}")
        profile_timezone = (getattr(profile, "timezone", "") or "").strip()
        if profile_timezone:
            co.set_argument(f"--timezone={profile_timezone}")
        if webrtc_disabled:
            co.set_argument("--disable-non-proxied-udp")

    # Docker's default seccomp profile blocks Chromium's user/PID namespace
    # setup even when chromium-sandbox is installed.  Keep the fallback
    # container-only: local development still uses Chromium's normal sandbox.
    if is_docker:
        co.set_argument("--no-sandbox")
        # 无 GPU 容器默认 WebGL 为 null，容易触发 Google BotGuard / reCAPTCHA；
        # 显式启用 SwiftShader 软渲染补齐 WebGL/WebGL2 上下文。
        for arg in _DOCKER_WEBGL_ARGS:
            co.set_argument(arg)

    # 桌面端人工验证通过客户端内 CDP 画面完成：Chrome 应用会被隐藏，但页面
    # 仍必须保持为真实的有头浏览器并持续渲染，避免后台窗口节流造成画面停顿。
    if not is_docker and platform_paths.desktop_enabled() and not headless:
        co.set_argument("--disable-background-timer-throttling")
        co.set_argument("--disable-backgrounding-occluded-windows")
        co.set_argument("--disable-renderer-backgrounding")

    if headless:
        co.headless()

    # 代理
    if profile is not None and getattr(profile, "proxy_type", "") and getattr(profile, "proxy_host", ""):
        proxy_url = f"{profile.proxy_type}://{profile.proxy_host}:{profile.proxy_port}"
        co.set_argument(f"--proxy-server={proxy_url}")

    return co


def _page_text_snapshot(page) -> tuple[str, str, str]:
    """安全读取当前页面 (url, html, inner_text)。"""
    check_active_cancel()
    try:
        url = safe_url(page)
    except CancelledError:
        raise
    except Exception:
        url = ""
    try:
        html = page.html or ""
    except CancelledError:
        raise
    except Exception:
        html = ""
    text = ""
    try:
        text = str(page.run_js("return document.body ? document.body.innerText : ''") or "")
    except CancelledError:
        raise
    except Exception:
        pass
    return url, html, text


def diagnose_google_login_state(
    url: str,
    html: str,
    text: str = "",
    *,
    has_totp: bool = False,
    phase: str = "login",
) -> LoginOutcome | None:
    """根据 Google 页面 URL、HTML 与可见文本诊断登录阻塞原因。

    返回 None 表示当前页面未命中明确的阻塞/错误特征。
    """
    url_lower = (url or "").casefold()
    html_lower = (html or "").casefold()
    text_lower = (text or "").casefold()
    # 优先使用可见文本，缺失时回退到 HTML，避免单测只提供 HTML 时漏检。
    haystack = text_lower or html_lower
    clean_url = _sanitize_url_for_display(url)

    # 0. 截图中的 Google 账号废弃页：无可用验证入口，必须优先于 reCAPTCHA
    # 与通用 login_rejected 判定，立即停止且不进入人工接管/打码器。
    if is_google_account_abandoned(url, html, text):
        return LoginOutcome(
            success=False,
            reason=ABANDONED_STOP_MESSAGE,
            error_code="account_abandoned",
            step=phase,
            url=clean_url,
            needs_manual=False,
        )

    # 验证方式选择页只提供非 Authenticator 方式时，也视为废弃号。此判定必须
    # 早于通用 selection 人工接管和短信/通行密钥判定。
    if text_indicates_selection_without_authenticator(url_lower, haystack):
        return LoginOutcome(
            success=False,
            reason=ABANDONED_STOP_MESSAGE,
            error_code="account_abandoned",
            step=phase,
            url=clean_url,
            needs_manual=False,
        )

    # 1. reCAPTCHA / 人机验证
    is_known_non_captcha = any(m in url_lower for m in _KNOWN_NON_CAPTCHA_CHALLENGES)
    if (
        "challenge/recaptcha" in url_lower
        or "challenge/captcha" in url_lower
        or "confirm you're not a robot" in haystack
        or "confirm you’re not a robot" in haystack
        or "type the text you hear or see" in haystack
        or "输入您听到或看到的文字" in haystack
        or (
            "accounts.google.com" in url_lower
            and "challenge" in url_lower
            and not is_known_non_captcha
            and "google.com/recaptcha/" in html_lower
        )
    ):
        return LoginOutcome(
            success=False,
            reason="触发 Google reCAPTCHA 人机验证，请打开远程桌面 (noVNC) 手动完成验证后点击“继续登录”",
            error_code="captcha_required",
            step=phase,
            url=clean_url,
            needs_manual=True,
        )

    # 2. 账号不存在
    if (
        "couldn't find your google account" in haystack
        or "couldn’t find your google account" in haystack
        or "找不到您的 google 账号" in haystack
        or "找不到您的google账号" in haystack
    ):
        return LoginOutcome(
            success=False,
            reason="Google 账号不存在，请检查邮箱拼写",
            error_code="invalid_credentials",
            step="email",
            url=clean_url,
            needs_manual=False,
        )

    # 3. 密码错误 / Google 提示密码最近已变更（说明输入的仍是旧密码，重试没有意义）
    if (
        "your password was changed" in haystack
        or (
            "密码" in haystack
            and ("前更改" in haystack or "前修改" in haystack or "已更改" in haystack and "前" in haystack)
            and ("已于" in haystack or "已在" in haystack or "已更改" in haystack or "已修改" in haystack)
        )
    ):
        return LoginOutcome(
            success=False,
            reason="Google 提示账号密码已变更，当前保存的密码无效，请更新账号密码后重试",
            error_code="invalid_credentials",
            step="password",
            url=clean_url,
            needs_manual=False,
        )

    if (
        "wrong password" in haystack
        or "密码错误" in haystack
        or "try again or click forgot password" in haystack
    ):
        return LoginOutcome(
            success=False,
            reason="Google 账号密码错误，请核对账号密码",
            error_code="invalid_credentials",
            step="password",
            url=clean_url,
            needs_manual=False,
        )

    # 4. 账号被停用/删除
    if (
        "disabled" in url_lower
        or "deletedaccount" in url_lower
        or "your account has been disabled" in haystack
        or "您的账号已被停用" in haystack
    ):
        return LoginOutcome(
            success=False,
            reason="Google 账号已被停用或删除",
            error_code="login_rejected",
            step=phase,
            url=clean_url,
            needs_manual=False,
        )

    # 5. Google 拒绝登录 / 环境不被信任
    if (
        "deniedsigninrejected" in url_lower
        or "/signin/rejected" in url_lower
        or "this browser or app may not be secure" in haystack
        or "此浏览器或应用可能不安全" in haystack
        or "couldn't sign you in" in haystack
        or "couldn’t sign you in" in haystack
        or "无法登录" in haystack
    ):
        return LoginOutcome(
            success=False,
            reason="Google 拒绝了此次登录（IP/风控受限或浏览器环境被拦截），建议更换干净代理或打开远程桌面 (noVNC) 查看详情",
            error_code="login_rejected",
            step=phase,
            url=clean_url,
            needs_manual=True,
        )

    # 6. 2FA / TOTP 验证页（须在短信验证之前判断，避免被 "Get a verification code from the Google Authenticator app" 误命中）
    if "challenge/totp" in url_lower:
        if (
            "wrong code" in haystack
            or "invalid code" in haystack
            or "验证码有误" in haystack
            or "代码不正确" in haystack
            or "驗證碼有誤" in haystack
        ):
            return LoginOutcome(
                success=False,
                reason="2FA (TOTP) 验证码校验失败，请检查 TOTP 密钥或容器系统时间，也可在远程桌面 (noVNC) 手动输入",
                error_code="invalid_credentials",
                step="totp",
                url=clean_url,
                needs_manual=True,
            )
        if not has_totp:
            return LoginOutcome(
                success=False,
                reason="账号开启了 2FA 验证，但未配置 TOTP 密钥；请补充密钥或打开远程桌面 (noVNC) 手动完成验证",
                error_code="invalid_credentials",
                step="totp",
                url=clean_url,
                needs_manual=True,
            )
        return None

    # 7. 设备推送确认
    if "challenge/dp" in url_lower or "challenge/az" in url_lower:
        return LoginOutcome(
            success=False,
            reason="Google 要求在已登录设备/手机上确认本次登录，请打开远程桌面 (noVNC) 切换其他验证方式或在设备上确认",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

    # 8. 验证方式选择页（须在短信验证之前判断，避免页面内 Authenticator 选项文本误命中短信关键词）
    if is_selection_challenge_url(url_lower):
        return LoginOutcome(
            success=False,
            reason="Google 需要选择二次验证方式（未能自动切换至 2FA 验证器），请打开远程桌面 (noVNC) 手动选择验证方式",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

    # 9. 手机短信/语音验证（排除 Google Authenticator 文案误命中）
    is_authenticator_hint = any(
        kw in haystack
        for kw in (
            "google authenticator",
            "authenticator app",
            "身份验证器",
            "身份驗證器",
            "验证器应用",
            "驗證器應用程式",
        )
    )
    if (
        "challenge/iap" in url_lower
        or "challenge/ipp" in url_lower
        or "challenge/sms" in url_lower
        or "confirm your phone number" in haystack
        or (
            not is_authenticator_hint
            and ("get a verification code" in haystack or "获取验证码" in haystack)
        )
    ):
        return LoginOutcome(
            success=False,
            reason="Google 要求手机/短信验证，请打开远程桌面 (noVNC) 手动完成验证后点击“继续登录”",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

    # 10. 其他需要人工选择或确认的 challenge 页（如通行密钥/离线安全码/备用邮箱/安全密钥）
    if any(marker in url_lower for marker in (
        "challenge/kpe",
        "challenge/kpp",
        "challenge/sk",
        "challenge/pk",
        "challenge/bc",
        "challenge/ipe",
        "challenge/ootp",
    )):
        return LoginOutcome(
            success=False,
            reason="Google 需要额外的二次验证（如通行密钥/安全码/备用邮箱），请打开远程桌面 (noVNC) 手动完成验证",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

    return None


def _abandoned_login_outcome(
    url: str,
    html: str = "",
    text: str = "",
    *,
    has_totp: bool = False,
    phase: str = "login",
) -> LoginOutcome | None:
    """仅当页面精确命中 Google 废弃号入口时生成立即终止结果。"""
    if not is_google_account_abandoned(url, html, text):
        return None
    return diagnose_google_login_state(
        url,
        html,
        text,
        has_totp=has_totp,
        phase=phase,
    ) or LoginOutcome(
        success=False,
        reason=ABANDONED_STOP_MESSAGE,
        error_code="account_abandoned",
        step=phase,
        url=_sanitize_url_for_display(url),
        needs_manual=False,
    )


def _selection_no_totp_outcome(url: str, *, phase: str) -> LoginOutcome:
    return LoginOutcome(
        success=False,
        reason=ABANDONED_STOP_MESSAGE,
        error_code="account_abandoned",
        step=phase,
        url=_sanitize_url_for_display(url),
        needs_manual=False,
    )


_MYACCOUNT_INTERSTITIAL_PATH_MARKERS = (
    "/verification/",
    "/interstitials/",
    "/signin/v2/",
)
_MYACCOUNT_IDENTITY_WAIT_SECONDS = 5.0
_MYACCOUNT_IDENTITY_POLL_SECONDS = 0.4


def _is_myaccount_interstitial_url(url: str) -> bool:
    """判断是否为 myaccount.google.com 下的登录拦截/引导页（尚未真正完成登录）。"""
    host, path = _url_host_path(url)
    if host != "myaccount.google.com" and not host.endswith(".myaccount.google.com"):
        return False
    if any(marker in path for marker in _MYACCOUNT_INTERSTITIAL_PATH_MARKERS):
        return True
    if path == "/intro" or path.startswith("/intro/"):
        return True
    # 仅查看真实 path；Selfie/Verification 页面常把 accounts.google.com/ServiceLogin
    # 放在 next 查询参数里，绝不能因此把 accounts.google.com 的账号选择页误判成引导页。
    return "/servicelogin" in path


def _is_myaccount_authenticated_url(url: str) -> bool:
    """判断 URL 是否为可展示已登录账号身份的 myaccount 页面。"""
    url_lower = (url or "").casefold()
    host, path = _url_host_path(url_lower)
    return (
        host == "myaccount.google.com"
        and not _is_myaccount_interstitial_url(url_lower)
        and "account/about" not in path
        and ("/signinoptions/" in path or "signin" not in path)
        and "sessionexpired" not in path
    )


def _wait_for_myaccount_identity(
    page,
    email: str,
    *,
    timeout: float | None = None,
    poll_interval: float = _MYACCOUNT_IDENTITY_POLL_SECONDS,
    cancel_token=None,
) -> tuple[str, str]:
    """等待 myaccount 页面异步渲染目标邮箱，避免将加载中误判成其他账号。

    页面仍停在正常 myaccount URL 时持续轮询；一旦目标邮箱出现立即返回，
    若页面已转到登录/引导/非 myaccount 页面则提前退出，交给原流程判断。
    """
    identity_candidates = _email_identity_candidates(email)
    wait_seconds = _MYACCOUNT_IDENTITY_WAIT_SECONDS if timeout is None else timeout
    deadline = time.monotonic() + max(0.0, wait_seconds)

    while True:
        check_active_cancel(cancel_token)
        url, html, _ = _page_text_snapshot(page)
        if not _is_myaccount_authenticated_url(url):
            return url, html
        html_lower = html.casefold()
        if any(candidate in html_lower for candidate in identity_candidates):
            return url, html

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return url, html
        sleep_active_cancel(min(max(0.05, poll_interval), remaining), cancel_token)


def _wait_for_login_success(page, email: str, timeout: float = 20.0,
                            poll_interval: float = 0.5) -> bool:
    """轮询 Google 登录后的重定向，直到确认目标账号已登录。

    密码提交后 Google 可能先停在 ``RotateCookiesPage``、
    ``ServiceLogin`` 或短暂的 ``challenge`` URL，随后才回到
    ``myaccount.google.com``。一次性读取 URL 会产生“登录失败”的假阴性。
    该函数只读取当前页面状态，不执行额外导航；超时后再做一次头像兜底检查。
    """
    raw_target = (email or "").strip().casefold()
    identity_candidates = _email_identity_candidates(email)
    deadline = time.monotonic() + max(0.0, timeout)

    def _snapshot() -> tuple[str, str]:
        check_active_cancel()
        try:
            url = safe_url(page)
        except CancelledError:
            raise
        except Exception:
            url = ""
        try:
            html = (page.html or "").casefold()
        except CancelledError:
            raise
        except Exception:
            html = ""
        return url.casefold(), html

    def _is_success(url: str, html: str) -> bool:
        if _is_myaccount_interstitial_url(url):
            return False
        # 页面明确带目标账号身份时，myaccount 主页/子页均可视为成功。
        has_identity = any(candidate in html for candidate in identity_candidates)
        host, path = _url_host_path(url)
        is_signinoptions = (
            host == "myaccount.google.com" and "/signinoptions/" in path
        )
        is_account_page = (
            host == "myaccount.google.com"
            and "account/about" not in path
            and (is_signinoptions or "signin" not in path)
            and "sessionexpired" not in path
        )
        if is_account_page and (has_identity or not raw_target):
            return True

        # 登录完成后的 Google 页面有时不是 myaccount（例如首页/服务页），
        # 但页面 HTML 会包含目标账号身份。排除登录和验证中的 URL。
        if _is_google_identifier_url(url) or _is_account_chooser_url(url):
            return False
        return (
            _is_google_host(host)
            and has_identity
            and not any(
                marker in path
                for marker in (
                    "/signin",
                    "servicelogin",
                    "challenge",
                    "sessionexpired",
                    "rotatecookiespage",
                    "speedbump/",
                )
            )
        )

    while True:
        check_active_cancel()
        url, html = _snapshot()
        if _is_success(url, html):
            return True
        if time.monotonic() >= deadline:
            break
        sleep_active_cancel(min(max(0.05, poll_interval), max(0.0, deadline - time.monotonic())))

    # 若当前明确停留在登录后引导/拦截页或 speedbump 页，不得用头像元素误判已登录。
    last_url, _ = _snapshot()
    if (
        _is_myaccount_interstitial_url(last_url)
        or _is_account_chooser_url(last_url)
        or _is_google_identifier_url(last_url)
        or "speedbump/" in _url_host_path(last_url)[1]
    ):
        return False

    # 最后的可见账号菜单检查，兼容页面 HTML 暂未包含邮箱但已完成登录的情况。
    try:
        avatar = (
            safe_ele(page, "@aria-label=Google Account", timeout=2)
            or safe_ele(page, "img.gb_q", timeout=1)
            or safe_ele(page, 'css:a[href*="SignOutOptions"]', timeout=1)
        )
    except CancelledError:
        raise
    except Exception:
        avatar = None
    return bool(avatar)


_LOGIN_SKIP_LABELS = (
    # 中文
    "以后再说",
    "稍后再说",
    "稍后",
    "暂不",
    "暂不设置",
    "现在不设置",
    "以后",
    "跳过",
    "不用了",
    "以後再說",
    "稍後再說",
    "稍後",
    "暫不",
    "暫不設定",
    "現在不設定",
    "跳過",
    "不用了",
    # English
    "Not now",
    "Maybe later",
    "Remind me later",
    "Later",
    "Skip",
    "Skip for now",
    "No thanks",
    "No, thanks",
    "Dismiss",
    # Tiếng Việt
    "Để sau",
    "Để sau đã",
    "Không phải bây giờ",
    "Bỏ qua",
    # 日本語
    "後で",
    "あとで",
    "今はしない",
    "スキップ",
    # 한국어
    "나중에",
    "지금은 안 함",
    "지금 안 함",
    "건너뛰기",
    # Bahasa Indonesia / Melayu
    "Nanti saja",
    "Tidak sekarang",
    "Lewati",
    "Kemudian",
    "Bukan sekarang",
    "Langkau",
    # ไทย
    "ไว้ทีหลัง",
    "ไม่ใช่ตอนนี้",
    "ข้าม",
    # Türkçe
    "Şimdi değil",
    "Daha sonra",
    "Atla",
    # Русский / Українська
    "Не сейчас",
    "Позже",
    "Пропустить",
    "Не зараз",
    "Пізніше",
    "Пропустити",
    # Deutsch
    "Nicht jetzt",
    "Später",
    "Überspringen",
    # Français
    "Pas maintenant",
    "Plus tard",
    "Ignorer",
    # Español
    "Ahora no",
    "Más tarde",
    "Omitir",
    # Português
    "Agora não",
    "Mais tarde",
    "Pular",
    # Italiano
    "Non ora",
    "Più tardi",
    "Salta",
    # Nederlands
    "Niet nu",
    "Overslaan",
    # Polski
    "Nie teraz",
    "Później",
    "Pomiń",
    # Čeština / Slovenčina
    "Teď ne",
    "Později",
    "Přeskočit",
    "Teraz nie",
    "Neskôr",
    "Preskočiť",
    # Română
    "Nu acum",
    "Mai târziu",
    "Omite",
    # Magyar
    "Most nem",
    "Később",
    "Kihagyás",
    # Svenska / Dansk / Norsk / Suomi
    "Inte nu",
    "Senare",
    "Hoppa över",
    "Ikke nu",
    "Senere",
    "Spring over",
    "Ikke nå",
    "Hopp over",
    "Ei nyt",
    "Myöhemmin",
    "Ohita",
    # Ελληνικά
    "Όχι τώρα",
    "Αργότερα",
    "Παράλειψη",
    # Български / Hrvatski / Srpski
    "Не сега",
    "По-късно",
    "Пропусни",
    "Ne sada",
    "Kasnije",
    "Preskoči",
    "Не сада",
    "Касније",
    # Lietuvių / Latviešu / Eesti
    "Ne dabar",
    "Vėliau",
    "Praleisti",
    "Ne tagad",
    "Vēlāk",
    "Izlaist",
    "Mitte praegu",
    "Hiljem",
    "Jäta vahele",
    # हिन्दी
    "अभी नहीं",
    "बाद में",
    "छोड़ें",
    # العربية / فارسی / עברית
    "ليس الآن",
    "لاحقًا",
    "لاحقا",
    "تخطي",
    "الان نه",
    "بعداً",
    "بعدا",
    "לא עכשיו",
    "מאוחר יותר",
    "דלג",
    # Filipino / Kiswahili
    "Mamaya na",
    "Huwag muna",
    "Laktawan",
    "Si sasa",
    "Baadaye",
    "Ruka",
    # Català
    "Ara no",
    "Més tard",
    "Omet",
)


def _is_google_skip_structural_url(url: str) -> bool:
    """是否为 myaccount 登录后引导/验证页 —— 未知语言时可用结构特征兜底识别「跳过」按钮。"""
    host, path = _url_host_path(url)
    if host != "myaccount.google.com":
        return False
    if any(marker in path for marker in ("/verification/", "/interstitials/")):
        return True
    return path == "/intro" or path.startswith("/intro/")


def _parse_skip_click_result(raw: str) -> dict[str, Any] | None:
    """解析跳过按钮扫描脚本返回的 JSON（{text, x, y}）；旧式纯文本返回 None。"""
    raw = (raw or "").strip()
    if not raw.startswith("{"):
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    text = str(data.get("text") or "").strip()
    if not text:
        return None
    parsed: dict[str, Any] = {"text": text, "x": None, "y": None}
    try:
        parsed["x"] = float(data.get("x"))
        parsed["y"] = float(data.get("y"))
    except (TypeError, ValueError):
        parsed["x"] = parsed["y"] = None
    return parsed


def _dispatch_real_mouse_click(page, x: float, y: float) -> bool:
    """通过 CDP 在视口坐标 (x, y) 发送真实鼠标点击。

    Google Wiz/Material 按钮会忽略脚本合成的 el.click()（isTrusted=false），
    必须走 Input.dispatchMouseEvent 才能得到和真人点击一致的结果。
    """
    run_cdp = getattr(page, "run_cdp", None)
    if not callable(run_cdp):
        return False
    try:
        run_cdp("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
        run_cdp(
            "Input.dispatchMouseEvent",
            type="mousePressed",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )
        run_cdp(
            "Input.dispatchMouseEvent",
            type="mouseReleased",
            x=x,
            y=y,
            button="left",
            clickCount=1,
        )
        return True
    except CancelledError:
        raise
    except Exception:
        return False


def _click_login_skip(page) -> str:
    """点击登录后的可跳过提示，返回命中的按钮文字。

    单独用元素定位容易受页面刚刷新、按钮由 c-wiz 延迟挂载影响；这里用实时
    DOM 扫描并按可见性过滤。Passkey 引导页使用 "以后再说" / "Not now" /
    "Để sau" 等多语言文案，并在 myaccount 引导页支持语言无关的按钮结构兜底。
    点击优先走 CDP 真实鼠标事件（Google 按钮会忽略 JS 合成 click），
    iframe 内或 CDP 不可用时退回 JS click。
    """
    labels = json.dumps(_LOGIN_SKIP_LABELS, ensure_ascii=False)
    try:
        current_url = safe_url(page) or ""
    except CancelledError:
        raise
    except Exception:
        current_url = ""
    structural = "true" if _is_google_skip_structural_url(current_url) else "false"

    js_template = r"""
    return (function(labels) {
      var trustedClick = __ACC_SKIP_TRUSTED__;
      var allowStructural = __ACC_SKIP_STRUCTURAL__;
      var wanted = labels.map(function(value) {
        return String(value).trim().toLowerCase();
      });
      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        if (el.getAttribute('aria-disabled') === 'true' || el.disabled) return false;
        var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.visibility === 'hidden' || style.display === 'none' || style.pointerEvents === 'none')) {
          return false;
        }
        return true;
      }
      function normalizedText(el) {
        return String(el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      }
      function triggerClick(el) {
        try {
          if (el.scrollIntoView) el.scrollIntoView({ block: 'center', inline: 'center' });
        } catch (e) {}
        try {
          var tag = (el.tagName || '').toUpperCase();
          if (tag !== 'BUTTON' && tag !== 'A') {
            el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
            el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
          }
        } catch (e) {}
        el.click();
      }
      function centerOf(el) {
        try {
          if (el.scrollIntoView) el.scrollIntoView({ block: 'center', inline: 'center' });
        } catch (e) {}
        var rect = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
        if (!rect || !rect.width || !rect.height) return null;
        var x = rect.left + rect.width / 2;
        var y = rect.top + rect.height / 2;
        if (x < 0 || y < 0 || x > window.innerWidth || y > window.innerHeight) return null;
        return { x: x, y: y };
      }
      function finish(el, text) {
        if (trustedClick) {
          var pos = centerOf(el);
          return JSON.stringify({ text: text, x: pos ? pos.x : null, y: pos ? pos.y : null });
        }
        triggerClick(el);
        return JSON.stringify({ text: text, x: null, y: null });
      }
      function isPrimary(el) {
        try {
          if (el.classList && (el.classList.contains('k8QpJ') || el.classList.contains('nCP5yc'))) return true;
          return !!(el.querySelector && el.querySelector('.VfPpkd-LgbsSe.k8QpJ, .VfPpkd-LgbsSe.nCP5yc'));
        } catch (e) {
          return false;
        }
      }
      var selectorGroups = [
        'button, a, [role="button"], [role="link"], [jsname][role="link"], [jsname="LgbsSe"], .VfPpkd-LgbsSe',
        '[jsaction*="click:"]'
      ];
      for (var g = 0; g < selectorGroups.length; g++) {
        var nodes = document.querySelectorAll(selectorGroups[g]);
        var matched = null;
        for (var i = 0; i < nodes.length; i++) {
          var node = nodes[i];
          if (!isVisible(node)) continue;
          var text = normalizedText(node);
          if (wanted.indexOf(text.toLowerCase()) !== -1) {
            if (!matched || matched.contains(node)) {
              matched = node;
            }
          }
        }
        if (matched) {
          return finish(matched, normalizedText(matched));
        }
      }
      if (allowStructural) {
        // 语言无关兜底：Google 引导页底部操作栏（jsname=DH6Rkf）通常是
        // 一个主操作按钮（Continue，Material 填充按钮 k8QpJ/nCP5yc）加一个次要按钮
        // （Not now / Để sau / 以后再说 ...）。不依赖文案，选非主按钮。
        var bar = document.querySelector('div[jsname="DH6Rkf"]');
        if (bar) {
          var clickNodes = bar.querySelectorAll('[jsaction*="click:"], button, [role="button"]');
          var items = [];
          var indexByText = {};
          for (var k = 0; k < clickNodes.length; k++) {
            var cand = clickNodes[k];
            if (!isVisible(cand)) continue;
            var label = normalizedText(cand);
            if (!label || label.length > 40) continue;
            var key = label.toLowerCase();
            if (!(key in indexByText)) {
              indexByText[key] = items.length;
              items.push({ el: cand, text: label, primary: isPrimary(cand) });
            } else if (isPrimary(cand)) {
              items[indexByText[key]].primary = true;
            }
          }
          var primaryCount = 0;
          for (var p = 0; p < items.length; p++) {
            if (items[p].primary) primaryCount++;
          }
          if (items.length >= 2 && primaryCount === 1) {
            for (var q = 0; q < items.length; q++) {
              if (!items[q].primary) {
                return finish(items[q].el, items[q].text);
              }
            }
          }
        }
      }
      return '';
    })(__ACC_LOGIN_SKIP_LABELS__)
    """
    js_template = (
        js_template.replace("__ACC_LOGIN_SKIP_LABELS__", labels)
        .replace("__ACC_SKIP_STRUCTURAL__", structural)
    )
    js_trusted = js_template.replace("__ACC_SKIP_TRUSTED__", "true")
    js_legacy = js_template.replace("__ACC_SKIP_TRUSTED__", "false")

    def _run_js(surface, script: str) -> str:
        try:
            return str(surface.run_js(script) or "").strip()
        except CancelledError:
            raise
        except Exception:
            return ""

    check_active_cancel()
    raw = _run_js(page, js_trusted)
    if raw:
        parsed = _parse_skip_click_result(raw)
        if parsed is None:
            # 兼容返回纯文本的实现/测试桩
            return raw
        if parsed["x"] is not None and _dispatch_real_mouse_click(page, parsed["x"], parsed["y"]):
            return parsed["text"]
        # 坐标不可用或 CDP 不可用时，退回 JS 合成点击
        legacy_raw = _run_js(page, js_legacy)
        legacy = _parse_skip_click_result(legacy_raw)
        if legacy is not None:
            return legacy["text"]
        return parsed["text"]

    surfaces = []
    try:
        surfaces.extend(page.get_frames() or [])
    except CancelledError:
        raise
    except Exception:
        pass
    for surface in surfaces:
        check_active_cancel()
        frame_raw = _run_js(surface, js_legacy)
        if not frame_raw:
            continue
        parsed = _parse_skip_click_result(frame_raw)
        if parsed is None:
            return frame_raw
        return parsed["text"]
    return ""


_ACCOUNT_SWITCH_LABELS = (
    "Use another account",
    "Add another account",
    "使用其他账号",
    "添加其他账号",
    "使用其他帳戶",
    "新增其他帳戶",
    "Utiliser un autre compte",
    "Anderes Konto verwenden",
    "Usar otra cuenta",
    "Utilizar outra conta",
    "別のアカウントを使用",
    "다른 계정 사용",
    "Gunakan akun lain",
    "Dùng tài khoản khác",
    "Использовать другой аккаунт",
    "Başka bir hesap kullan",
    "ใช้บัญชีอื่น",
)


def _select_or_switch_account_on_chooser(
    page,
    email: str,
    *,
    switch_only: bool = False,
) -> str:
    """在 Google 账号选择页选择目标账号，或点击“使用其他账号”。

    返回 ``selected`` / ``use_another`` / 空字符串。账号项即使显示 Signed out
    也可以点击，点击后 Google 会进入该账号的密码或邮箱登录步骤。
    """
    candidates = json.dumps(
        sorted(_email_identity_candidates(email)),
        ensure_ascii=False,
    )
    labels = json.dumps(_ACCOUNT_SWITCH_LABELS, ensure_ascii=False)
    switch_only_js = "true" if switch_only else "false"
    js = r"""
    return (function(candidates, labels, switchOnly) {
      var wanted = candidates.map(function(value) {
        return String(value).trim().toLowerCase();
      });
      var switchLabels = labels.map(function(value) {
        return String(value).trim().toLowerCase();
      });
      function isVisible(el) {
        if (!el || !el.getClientRects || !el.getClientRects().length) return false;
        if (el.getAttribute('aria-disabled') === 'true' || el.disabled) return false;
        var style = window.getComputedStyle ? window.getComputedStyle(el) : null;
        if (style && (style.visibility === 'hidden' || style.display === 'none' || style.pointerEvents === 'none')) {
          return false;
        }
        return true;
      }
      function normalizedText(el) {
        return String(el.innerText || el.textContent || '').replace(/\s+/g, ' ').trim();
      }
      function triggerClick(el) {
        try {
          if (el.scrollIntoView) el.scrollIntoView({ block: 'center', inline: 'center' });
        } catch (e) {}
        try {
          var tag = (el.tagName || '').toUpperCase();
          if (tag !== 'BUTTON' && tag !== 'A') {
            el.dispatchEvent(new MouseEvent('mousedown', { bubbles: true, cancelable: true, view: window }));
            el.dispatchEvent(new MouseEvent('mouseup', { bubbles: true, cancelable: true, view: window }));
          }
        } catch (e) {}
        el.click();
      }
      if (!switchOnly) {
        var identities = document.querySelectorAll('[data-identifier]');
        for (var i = 0; i < identities.length; i++) {
          var identity = identities[i];
          if (!isVisible(identity)) continue;
          var value = String(identity.getAttribute('data-identifier') || '').trim().toLowerCase();
          if (wanted.indexOf(value) !== -1) {
            triggerClick(identity);
            return 'selected';
          }
        }
      }
      var selectors = 'button, a, [role="button"], [role="link"]';
      var nodes = document.querySelectorAll(selectors);
      var matched = null;
      for (var j = 0; j < nodes.length; j++) {
        var node = nodes[j];
        if (!isVisible(node)) continue;
        var text = normalizedText(node).toLowerCase();
        var aria = String(node.getAttribute('aria-label') || '').replace(/\s+/g, ' ').trim().toLowerCase();
        if (switchLabels.indexOf(text) !== -1 || switchLabels.indexOf(aria) !== -1) {
          if (!matched || matched.contains(node)) matched = node;
        }
      }
      if (matched) {
        triggerClick(matched);
        return 'use_another';
      }
      return '';
    })(__ACC_ACCOUNT_CANDIDATES__, __ACC_ACCOUNT_SWITCH_LABELS__, __ACC_SWITCH_ONLY__)
    """.replace("__ACC_ACCOUNT_CANDIDATES__", candidates).replace(
        "__ACC_ACCOUNT_SWITCH_LABELS__", labels
    ).replace("__ACC_SWITCH_ONLY__", switch_only_js)

    surfaces = [page]
    try:
        surfaces.extend(page.get_frames() or [])
    except CancelledError:
        raise
    except Exception:
        pass
    for surface in surfaces:
        check_active_cancel()
        try:
            action = str(surface.run_js(js) or "").strip()
            if action:
                return action
        except CancelledError:
            raise
        except Exception:
            continue
    return ""


def _wait_for_account_chooser_transition(
    page,
    timeout: float = 8.0,
) -> tuple[str, str, str]:
    """等待账号选择页完成异步跳转，避免刚点账号就抢先点“使用其他账号”。"""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        check_active_cancel()
        url, html, text = _page_text_snapshot(page)
        if not _is_account_chooser_url(url) or _has_password_input(page):
            return url, html, text
        if time.monotonic() >= deadline:
            return url, html, text
        sleep_active_cancel(0.35)


def _finish_login_challenges(
    page,
    email: str,
    totp_secret: str = "",
    *,
    timeout: float = 25.0,
    cancel_token=None,
) -> bool:
    """轮询登录后的二验切换、TOTP 与可跳过引导页，直到登录成功或超时。

    Google 在密码提交后可能先落到手机推送等非 TOTP 二验页，或异步跳到 Passkey 引导页；
    这里复用 _finish_login_with_diagnosis 统一完成自动切换 2FA 与跳过可跳过引导页。
    """
    return _finish_login_with_diagnosis(
        page,
        email,
        totp_secret,
        timeout=timeout,
        cancel_token=cancel_token,
    ).success


@dataclass
class BrowserInstance:
    """运行中的浏览器实例"""
    profile_id: int
    page: object = field(default=None, repr=False)
    data_dir: str = ""
    cookies: dict = field(default_factory=dict)
    account_id: int | None = None
    pid: int | None = None
    port: int | None = None
    state: BrowserInstanceState = "idle"
    active_ops: int = 0
    created_at: float = field(default_factory=time.time)
    last_active_at: float = field(default_factory=time.time)
    manual_since: float | None = None
    manual_reason: str = ""
    manual_view_sessions: int = 0
    task_count: int = 0
    last_action: str = ""


class BrowserManager:
    """管理所有 DrissionPage 浏览器实例"""

    def __init__(self):
        self._instances: dict[int, BrowserInstance] = {}
        self._state_lock = threading.RLock()
        # 串行化共享 X11 桌面上的窗口置顶操作，避免人工验证 keeper 与普通聚焦
        # 请求同时调用 CDP/xdotool 时产生相反顺序的焦点切换。
        self._focus_lock = threading.Lock()
        self._allocated_ports: set[int] = set()
        self._launching_profiles: set[int] = set()
        self._storage_lock = threading.Lock()
        self._post_stop_tasks: set[asyncio.Task] = set()
        platform_paths.ensure_private_dir(PROFILES_DIR)

    @staticmethod
    def _load_mapping() -> dict[str, str]:
        mapping_file = PROFILES_DIR / ".mapping.json"
        if not mapping_file.exists():
            return {}
        try:
            raw = json.loads(mapping_file.read_text())
            return raw if isinstance(raw, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _save_mapping(mapping: dict[str, str]) -> None:
        platform_paths.ensure_private_dir(PROFILES_DIR)
        mapping_file = PROFILES_DIR / ".mapping.json"
        tmp_file = PROFILES_DIR / ".mapping.json.tmp"
        tmp_file.write_text(json.dumps(mapping, indent=2))
        tmp_file.replace(mapping_file)

    def _get_data_dir(self, profile_id: int, account_email: str = "") -> Path:
        """获取 profile 对应的 user-data-dir"""
        with self._storage_lock:
            mapping = self._load_mapping()
            key = str(profile_id)
            need_new = key not in mapping

            # 已有 mapping 但账号不匹配时，说明 profile 被重新关联了，需要新建目录
            if not need_new and account_email:
                email_prefix = account_email.split("@")[0].lower()
                existing_dir = mapping[key].lower()
                if email_prefix not in existing_dir:
                    logger.info(
                        f"[browser] profile {profile_id} 账号已变更, 重新分配目录 "
                        f"({mapping[key]} -> {account_email})"
                    )
                    need_new = True

            if need_new:
                prefix = account_email.split("@")[0] if account_email else f"profile{profile_id}"
                prefix = "".join(c if c.isalnum() or c in "._-" else "_" for c in prefix)
                short_id = uuid.uuid4().hex[:8]
                mapping[key] = f"{prefix}_{short_id}"
                self._save_mapping(mapping)

            data_dir = PROFILES_DIR / mapping[key]
            data_dir.mkdir(parents=True, exist_ok=True)
            return data_dir

    @staticmethod
    def _process_alive(pid: int | None) -> bool:
        """检测 PID 对应的进程是否存活（POSIX signal 0 + /proc 僵尸状态 Z/X 过滤）

        已知边界: 仅校验 PID 当前对应一个活进程, 无法区分是否为原浏览器进程。
        极端场景 (浏览器死亡 + OS 将相同 PID 复用给其他进程) 下会误判为存活。
        实际触发概率极低, 当前实现接受该边界条件。后续如需更严格校验,
        可引入 psutil.Process(pid).create_time() 比对启动时刻。
        """
        return is_pid_alive(pid)

    @staticmethod
    def _instance_pid(instance: BrowserInstance | None) -> int | None:
        """安全提取 instance 对应的浏览器进程 PID, 不可访问返回 None"""
        if not instance:
            return None
        if instance.page is not None:
            try:
                pid = instance.page.process_id
                if pid:
                    return pid
            except Exception:
                pass
        return instance.pid

    @classmethod
    def _check_alive(cls, instance: BrowserInstance | None) -> bool:
        """探活某个 instance 对应的浏览器进程"""
        return cls._process_alive(cls._instance_pid(instance))

    @staticmethod
    def _terminate_pid(pid: int | None) -> bool:
        """向 PID 发送 SIGTERM 强制退出, 成功返回 True"""
        if not pid or pid <= 0:
            return False
        current_pid = os.getpid()
        tree_pids = [
            p for p in list_process_tree_pids(pid) if p > 1 and p != current_pid
        ]
        if not tree_pids:
            tree_pids = [pid] if pid != current_pid else []
        sent_any = False
        for target_pid in reversed(tree_pids):
            try:
                os.kill(target_pid, signal.SIGTERM)
                sent_any = True
            except (ProcessLookupError, PermissionError, OSError):
                continue
        return sent_any

    @staticmethod
    def _terminate_process_tree(pid: int | None) -> dict[str, list[int]]:
        """优雅退出并兜底 SIGKILL 整棵 Chromium 进程树。"""
        return terminate_process_tree(pid, graceful_timeout=2.5, kill_timeout=1.5)

    @staticmethod
    def _is_port_available(port: int) -> bool:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind(("127.0.0.1", port))
                return True
        except OSError:
            return False

    def _allocate_port(self) -> int:
        """分配一个未被占用的本地调试端口（线程安全，支持在 _state_lock 内重入调用）。"""
        import random

        with self._state_lock:
            for _ in range(64):
                candidate = random.randint(BROWSER_PORT_MIN, BROWSER_PORT_MAX)
                if candidate in self._allocated_ports:
                    continue
                if self._is_port_available(candidate):
                    self._allocated_ports.add(candidate)
                    return candidate
            for candidate in range(BROWSER_PORT_MIN, BROWSER_PORT_MAX + 1):
                if candidate not in self._allocated_ports and self._is_port_available(candidate):
                    self._allocated_ports.add(candidate)
                    return candidate
        raise RuntimeError("没有可用的本地浏览器调试端口")

    def _release_port(self, port: int | None) -> None:
        if port is not None:
            with self._state_lock:
                self._allocated_ports.discard(port)

    @staticmethod
    def _clear_account_job(account_id: int | None) -> None:
        """浏览器停止或退出后清理该账号的托管自动化任务快照（保留运行中的纯 HTTP 任务）。"""
        if account_id is None:
            return
        try:
            from services.automation.job_manager import automation_job_manager

            automation_job_manager.clear_account(account_id)
        except Exception as exc:
            logger.debug(
                "[browser] 清理账号自动化任务快照失败 (account_id=%s): %s",
                account_id,
                exc,
            )

    def prune_dead_instances(self) -> list[int]:
        """剔除所有进程已退出的僵尸 instance, 返回被清理的 profile_id 列表

        典型触发场景: 用户在桌面手动关闭浏览器窗口 / Cmd+Q 强制退出后,
        后端 `_instances` 字典里仍残留记录, 导致 is_running 误报。

        注意: 进程已死后不再调用 page.quit() —— DrissionPage 内部会通过 CDP
        socket 通信, 进程不在了会卡到 socket 超时。直接丢弃 instance 引用,
        让 GC 回收即可。
        """
        with self._state_lock:
            snapshot = list(self._instances.items())

        dead: list[int] = [
            profile_id
            for profile_id, instance in snapshot
            if not self._check_alive(instance)
        ]

        cleared_account_ids: list[int] = []
        with self._state_lock:
            for profile_id in dead:
                inst = self._instances.pop(profile_id, None)
                clear_guide_form_runtime(profile_id)
                if inst and inst.port is not None:
                    self._allocated_ports.discard(inst.port)
                if inst and inst.account_id is not None:
                    cleared_account_ids.append(inst.account_id)
                logger.info(f"[browser] 清理僵尸 instance: profile_id={profile_id}")

        for account_id in cleared_account_ids:
            self._clear_account_job(account_id)

        return dead

    def force_clear_all(self) -> dict:
        """强制清空所有 instance 记录 (备用兜底方案)

        使用场景: 用户在桌面手动关闭多个浏览器后, 探活逻辑因 PID 复用等边界
        问题未能识别为僵尸, 此时一键清空所有运行中记录。

        对存活进程: 直接 SIGTERM 强制退出 (不调 page.quit() 避免 CDP 卡死),
        然后清空记录。失败也继续清空记录 —— "force" 语义保证后端状态归零。
        """
        cleared_alive: list[int] = []
        cleared_dead: list[int] = []
        killed_pids: list[int] = []

        with self._state_lock:
            popped = list(self._instances.items())
            self._instances.clear()
            self._allocated_ports.clear()
            self._launching_profiles.clear()

        for profile_id, instance in popped:
            clear_guide_form_runtime(profile_id)
            pid = self._instance_pid(instance)

            if self._process_alive(pid):
                cleared_alive.append(profile_id)
                if pid is not None and self._terminate_pid(pid):
                    killed_pids.append(pid)
            else:
                cleared_dead.append(profile_id)
            self._clear_account_job(instance.account_id)

        logger.info(
            f"[browser] force_clear_all: 清空 {len(cleared_alive)} 个存活 instance "
            f"(SIGTERM {len(killed_pids)} 个 PID), {len(cleared_dead)} 个僵尸 instance"
        )
        return {
            "cleared_alive": cleared_alive,
            "cleared_dead": cleared_dead,
            "killed_pids": killed_pids,
            "total": len(cleared_alive) + len(cleared_dead),
        }

    def is_running(self, profile_id: int) -> bool:
        with self._state_lock:
            instance = self._instances.get(profile_id)
        if instance is None:
            return False
        if self._check_alive(instance):
            return True
        # 僵尸 instance 自动清理
        with self._state_lock:
            popped = self._instances.pop(profile_id, None)
            if popped and popped.port is not None:
                self._allocated_ports.discard(popped.port)
            if popped is not None:
                clear_guide_form_runtime(profile_id)
        if popped is not None:
            self._clear_account_job(popped.account_id)
        logger.info(f"[browser] is_running 探测到僵尸 instance, 已清理: profile_id={profile_id}")
        return False

    def open_manual_view(self, profile_id: int) -> bool:
        """登记一个客户端内人工验证画面租约，保护目标浏览器不被回收或裁剪标签页。"""
        with self._state_lock:
            instance = self._instances.get(profile_id)
            if instance is None:
                return False
            instance.manual_view_sessions = max(0, instance.manual_view_sessions) + 1
            instance.last_active_at = time.time()
            return True

    def close_manual_view(self, profile_id: int) -> None:
        with self._state_lock:
            instance = self._instances.get(profile_id)
            if instance is not None:
                instance.manual_view_sessions = max(0, instance.manual_view_sessions - 1)

    @staticmethod
    def _macos_frontmost_pid() -> int | None:
        """读取 macOS 真正的前台应用 PID；不依赖 Linux 的 xdotool。"""
        script = (
            'ObjC.import("AppKit");'
            'var app=$.NSWorkspace.sharedWorkspace.frontmostApplication;'
            'JSON.stringify({pid:Number(app.processIdentifier)});'
        )
        try:
            result = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", script],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if result.returncode != 0:
                return None
            payload = json.loads(result.stdout.strip() or "{}")
            value = payload.get("pid")
            return int(value) if isinstance(value, (int, float)) and value > 0 else None
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    @staticmethod
    def _macos_activate_pid(pid: int) -> bool:
        """按 PID 激活 macOS 应用，并用 NSWorkspace 校验前台应用确实是目标。"""
        if pid <= 0:
            return False
        script = (
            'ObjC.import("AppKit");'
            f'var pid={int(pid)};'
            'var target=$.NSRunningApplication.runningApplicationWithProcessIdentifier(pid);'
            'if (!target) { JSON.stringify({ok:false,frontmost:-1}); } '
            'else { var ok=target.activateWithOptions(3); delay(0.15);'
            'var front=$.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier;'
            'JSON.stringify({ok:Boolean(ok),frontmost:Number(front)}); }'
        )
        try:
            result = subprocess.run(
                ["osascript", "-l", "JavaScript", "-e", script],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            if result.returncode != 0:
                return False
            payload = json.loads(result.stdout.strip() or "{}")
            return bool(payload.get("ok")) and int(payload.get("frontmost", -1)) == int(pid)
        except (OSError, ValueError, subprocess.SubprocessError):
            return False

    def get_running_ids(self) -> list[int]:
        self.prune_dead_instances()
        with self._state_lock:
            return list(self._instances.keys())

    def find_profile_id_by_page(self, page) -> int | None:
        """根据 DrissionPage 实例反查 profile_id, 找不到返回 None。"""
        with self._state_lock:
            for pid, inst in self._instances.items():
                if inst.page is page:
                    return pid
        return None

    @staticmethod
    def _is_headless_mode() -> bool:
        from services.runtime_config import get_bool
        return get_bool("headless_mode")

    @staticmethod
    def _is_auto_clean_enabled() -> bool:
        from services.runtime_config import get_bool
        return get_bool("auto_clean_storage")

    @staticmethod
    def _get_max_concurrent_browsers() -> int:
        from services.runtime_config import get_int
        # 0 表示不限制并发；正整数表示按需限流。
        return get_int("max_concurrent_browsers", default=0, min_value=0)

    @staticmethod
    def _get_idle_timeout_seconds() -> float:
        from services.runtime_config import get_int
        minutes = get_int("browser_idle_timeout_minutes", default=10, min_value=0, max_value=120)
        return float(minutes * 60)

    @staticmethod
    def _get_manual_wait_seconds() -> float:
        from services.runtime_config import get_int
        minutes = get_int("browser_manual_wait_minutes", default=20, min_value=5, max_value=120)
        return float(minutes * 60)

    @staticmethod
    def _get_max_rss_bytes() -> int:
        from services.runtime_config import get_int
        mb = get_int("browser_max_rss_mb", default=1200, min_value=0, max_value=8192)
        return mb * 1024 * 1024

    def acquire_activity(self, profile_id: int | None, action: str = "") -> bool:
        """标记浏览器正在执行自动化任务，防止并发淘汰或空闲回收误杀。"""
        if not profile_id:
            return False
        cleaned_action = (action or "").strip()
        with self._state_lock:
            inst = self._instances.get(profile_id)
            if inst is None:
                return False
            inst.active_ops += 1
            inst.state = "busy"
            inst.manual_since = None
            inst.manual_reason = ""
            inst.last_active_at = time.time()
            inst.task_count += 1
            if cleaned_action:
                inst.last_action = cleaned_action
            return True

    def release_activity(
        self,
        profile_id: int | None,
        *,
        needs_manual: bool = False,
        manual_reason: str = "",
    ) -> None:
        """释放浏览器自动化占用；若需人工在 noVNC 接管则转入 waiting_manual 保护态。"""
        if not profile_id:
            return
        now = time.time()
        with self._state_lock:
            inst = self._instances.get(profile_id)
            if inst is None:
                return
            inst.active_ops = max(0, inst.active_ops - 1)
            inst.last_active_at = now
            if inst.active_ops > 0:
                inst.state = "busy"
            elif needs_manual:
                inst.state = "waiting_manual"
                inst.manual_since = now
                inst.manual_reason = (manual_reason or "").strip()[:120]
            else:
                inst.state = "idle"
                inst.manual_since = None
                inst.manual_reason = ""

    def mark_waiting_manual(self, profile_id: int | None, reason: str = "") -> bool:
        """显式标记实例等待人工在 noVNC 中操作（延长回收宽限期）。"""
        if not profile_id:
            return False
        now = time.time()
        with self._state_lock:
            inst = self._instances.get(profile_id)
            if inst is None:
                return False
            if inst.active_ops <= 0:
                inst.state = "waiting_manual"
                inst.manual_since = now
                inst.manual_reason = (reason or "").strip()[:120]
            inst.last_active_at = now
            return True

    def touch_activity(self, profile_id: int | None) -> bool:
        """刷新浏览器活跃时间戳（如用户点击聚焦/操作远程桌面）。"""
        if not profile_id:
            return False
        now = time.time()
        with self._state_lock:
            inst = self._instances.get(profile_id)
            if inst is None:
                return False
            inst.last_active_at = now
            if inst.state == "waiting_manual":
                inst.manual_since = now
            return True

    def touch_activity_by_account(self, account_id: int | None) -> bool:
        """按 account_id 刷新其运行中浏览器的活跃时间戳（如打开/保存付款资料弹窗）。"""
        if not account_id:
            return False
        now = time.time()
        touched = False
        with self._state_lock:
            for inst in self._instances.values():
                if inst.account_id == account_id:
                    inst.last_active_at = now
                    if inst.state == "waiting_manual":
                        inst.manual_since = now
                    touched = True
        return touched

    def _save_instance_cookies_best_effort(self, instance: BrowserInstance) -> bool:
        """回收关闭前尽力将当前 Google Cookies 落库，避免登录态丢失。"""
        if not instance.account_id or not instance.page:
            return False
        try:
            from services.automation.persistence import save_browser_cookies

            return bool(save_browser_cookies(instance.account_id, instance.profile_id))
        except Exception as exc:
            logger.debug(
                "[browser] 回收前保存 cookies 失败 (profile_id=%s, account_id=%s): %s",
                instance.profile_id,
                instance.account_id,
                exc,
            )
            return False

    def _select_eviction_candidate(self, *, now_ts: float | None = None) -> int | None:
        """按 LRU 选出一个可安全腾位的浏览器（优先 idle，其次超时的 waiting_manual）。"""
        now = time.time() if now_ts is None else now_ts
        manual_limit = self._get_manual_wait_seconds()
        idle_candidates: list[tuple[float, int]] = []
        expired_manual: list[tuple[float, int]] = []
        with self._state_lock:
            for pid, inst in self._instances.items():
                if (
                    inst.active_ops > 0
                    or inst.state == "busy"
                    or getattr(inst, "manual_view_sessions", 0) > 0
                ):
                    continue
                if inst.state == "idle":
                    idle_candidates.append((inst.last_active_at, pid))
                elif inst.state == "waiting_manual":
                    since = inst.manual_since if inst.manual_since is not None else inst.last_active_at
                    if (now - since) >= manual_limit:
                        expired_manual.append((since, pid))
        if idle_candidates:
            idle_candidates.sort(key=lambda item: item[0])
            return idle_candidates[0][1]
        if expired_manual:
            expired_manual.sort(key=lambda item: item[0])
            return expired_manual[0][1]
        return None

    async def _evict_one_idle_browser(self, *, now_ts: float | None = None) -> int | None:
        """保存 Cookies 并关闭最久未使用的空闲浏览器，腾出一个并发槽位。"""
        candidate_id = self._select_eviction_candidate(now_ts=now_ts)
        if candidate_id is None:
            return None
        with self._state_lock:
            inst = self._instances.get(candidate_id)
        if (
            inst is None
            or inst.active_ops > 0
            or inst.state == "busy"
            or getattr(inst, "manual_view_sessions", 0) > 0
        ):
            return None
        logger.info("[browser] 并发/内存压力触发 LRU 自动回收空闲浏览器: profile_id=%s", candidate_id)
        await asyncio.to_thread(self._save_instance_cookies_best_effort, inst)
        try:
            await self.stop(candidate_id, auto_clean=True)
        except RuntimeError:
            return None
        return candidate_id

    def _trim_extra_tabs_sync(self, instance: BrowserInstance) -> int:
        """关闭空闲浏览器的多余后台标签页（仅保留 1 个主标签页）以降低渲染内存。"""
        if (
            not instance.page
            or instance.active_ops > 0
            or instance.state != "idle"
            or getattr(instance, "manual_view_sessions", 0) > 0
        ):
            return 0
        try:
            tab_ids = list(getattr(instance.page, "tab_ids", []) or [])
            if len(tab_ids) <= 1:
                return 0
            closed = 0
            for tab_id in tab_ids[1:]:
                try:
                    tab = instance.page.get_tab(tab_id)
                    if tab is not None:
                        tab.close()
                        closed += 1
                except Exception:
                    continue
            return closed
        except Exception:
            return 0

    async def reclaim_idle_browsers(
        self,
        *,
        force_pressure: bool = False,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        """巡检并回收超时空闲、单实例 RSS 超限、老化或人工等待超时的浏览器。"""
        now = time.time() if now_ts is None else now_ts
        pruned_dead = self.prune_dead_instances()

        idle_timeout = self._get_idle_timeout_seconds()
        manual_timeout = self._get_manual_wait_seconds()
        max_rss_bytes = self._get_max_rss_bytes()

        effective_idle_timeout = (
            max(60.0, idle_timeout / 2.0) if (force_pressure and idle_timeout > 0) else idle_timeout
        )

        with self._state_lock:
            snapshot = list(self._instances.values())

        to_reclaim: list[tuple[BrowserInstance, str]] = []
        to_trim: list[BrowserInstance] = []
        for inst in snapshot:
            if (
                inst.active_ops > 0
                or inst.state == "busy"
                or getattr(inst, "manual_view_sessions", 0) > 0
            ):
                continue
            if inst.state == "waiting_manual":
                since = inst.manual_since if inst.manual_since is not None else inst.last_active_at
                if (now - since) >= manual_timeout:
                    to_reclaim.append((inst, "manual_timeout"))
                continue

            idle_elapsed = max(0.0, now - inst.last_active_at)
            if effective_idle_timeout > 0 and idle_elapsed >= effective_idle_timeout:
                to_reclaim.append((inst, "pressure_idle" if force_pressure else "idle_timeout"))
                continue

            # 刚结束任务短时间内（正常水位下默认 60s）不做 RSS / 老化回收，避免打断连续操作（如登录后立刻切区）
            allow_non_timeout_reclaim = force_pressure or idle_elapsed >= BROWSER_RECLAIM_MIN_IDLE_SECONDS

            if max_rss_bytes > 0 and allow_non_timeout_reclaim:
                pid = self._instance_pid(inst)
                rss = await asyncio.to_thread(get_process_tree_rss_bytes, pid) if pid else 0
                if rss >= max_rss_bytes:
                    to_reclaim.append((inst, "rss_limit"))
                    continue

            if allow_non_timeout_reclaim and (
                inst.task_count >= BROWSER_AGED_MAX_TASKS
                or (now - inst.created_at) >= BROWSER_AGED_MAX_LIFETIME_SECONDS
            ):
                to_reclaim.append((inst, "aged"))
                continue

            to_trim.append(inst)

        reclaimed_ids: list[int] = []
        reasons: dict[int, str] = {}
        for inst, reason in to_reclaim:
            with self._state_lock:
                current = self._instances.get(inst.profile_id)
                if (
                    current is None
                    or current.active_ops > 0
                    or current.state == "busy"
                    or getattr(current, "manual_view_sessions", 0) > 0
                ):
                    continue
            logger.info(
                "[browser] 自动回收空闲浏览器: profile_id=%s, reason=%s",
                inst.profile_id,
                reason,
            )
            await asyncio.to_thread(self._save_instance_cookies_best_effort, inst)
            try:
                await self.stop(inst.profile_id, auto_clean=True)
                reclaimed_ids.append(inst.profile_id)
                reasons[inst.profile_id] = reason
            except RuntimeError:
                continue

        trimmed_tabs = 0
        for inst in to_trim:
            trimmed_tabs += await asyncio.to_thread(self._trim_extra_tabs_sync, inst)

        return {
            "reclaimed_profile_ids": reclaimed_ids,
            "reclaimed_count": len(reclaimed_ids),
            "reasons": reasons,
            "pruned_dead": pruned_dead,
            "trimmed_tabs": trimmed_tabs,
        }

    def get_pool_summary(self) -> dict[str, Any]:
        """返回当前浏览器池占用、各实例状态/RSS 与容器内存水位摘要。"""
        self.prune_dead_instances()
        now = time.time()
        max_concurrent = self._get_max_concurrent_browsers()
        with self._state_lock:
            launching_count = len(self._launching_profiles)
            snapshot = list(self._instances.values())

        instances_info: list[dict[str, Any]] = []
        busy_count = 0
        waiting_manual_count = 0
        idle_count = 0
        for inst in snapshot:
            pid = self._instance_pid(inst)
            rss_bytes = get_process_tree_rss_bytes(pid) if pid else 0
            if inst.state == "busy" or inst.active_ops > 0:
                state: BrowserInstanceState = "busy"
                busy_count += 1
            elif inst.state == "waiting_manual":
                state = "waiting_manual"
                waiting_manual_count += 1
            else:
                state = "idle"
                idle_count += 1
            instances_info.append(
                {
                    "profile_id": inst.profile_id,
                    "account_id": inst.account_id,
                    "state": state,
                    "pid": pid,
                    "rss_bytes": rss_bytes,
                    "rss_mb": round(rss_bytes / (1024 * 1024), 1) if rss_bytes > 0 else 0.0,
                    "idle_seconds": max(0, int(now - inst.last_active_at)),
                    "task_count": inst.task_count,
                    "manual_reason": inst.manual_reason,
                }
            )

        memory = get_memory_snapshot().to_dict()
        return {
            "running_count": len(instances_info),
            "launching_count": launching_count,
            "max_concurrent": max_concurrent,
            "busy_count": busy_count,
            "waiting_manual_count": waiting_manual_count,
            "idle_count": idle_count,
            "instances": instances_info,
            "memory": memory,
        }

    async def launch(
        self,
        profile,
        *,
        headless: bool | None = None,
        wait_timeout: float = 0.0,
        cancel_token=None,
    ) -> BrowserInstance:
        """启动 DrissionPage 浏览器实例（可选并发限流、LRU 空闲腾位、内存水位线与线程安全锁）。

        Args:
            profile: BrowserProfile ORM 对象或 profile_id
            headless: 强制指定无头模式, None 则读取数据库设置
            wait_timeout: 并发槽位占满时最多等待秒数（0 表示不排队立即报错）
            cancel_token: 可选取消令牌，等待槽位期间响应取消
        """
        from models.orm import BrowserProfile

        profile_id = profile.id if isinstance(profile, BrowserProfile) else profile
        account_id = getattr(profile, "account_id", None) if not isinstance(profile, int) else None
        account_email = ""
        if hasattr(profile, "account") and profile.account:
            account_email = profile.account.email
            if account_id is None:
                account_id = getattr(profile.account, "id", None)

        self.prune_dead_instances()
        with self._state_lock:
            if profile_id in self._instances or profile_id in self._launching_profiles:
                raise RuntimeError(f"Profile {profile_id} 已在运行中")

        deadline = time.monotonic() + max(0.0, wait_timeout)
        reserved_port: int | None = None

        async def _wait_slot_step(seconds: float = 0.5) -> None:
            if cancel_token is None:
                await asyncio.sleep(seconds)
                return
            if getattr(cancel_token, "is_cancelled", False):
                raise CancelledError("操作已取消")
            if not hasattr(cancel_token, "add_callback"):
                await asyncio.sleep(min(seconds, 0.1))
                return
            loop = asyncio.get_running_loop()
            wake_event = asyncio.Event()

            def _wake() -> None:
                try:
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(wake_event.set)
                except RuntimeError:
                    pass

            unreg = cancel_token.add_callback(_wake)
            try:
                if getattr(cancel_token, "is_cancelled", False):
                    raise CancelledError("操作已取消")
                try:
                    await asyncio.wait_for(wake_event.wait(), timeout=seconds)
                except TimeoutError:
                    pass
            finally:
                unreg()
            if getattr(cancel_token, "is_cancelled", False):
                raise CancelledError("操作已取消")

        while True:
            if cancel_token is not None and getattr(cancel_token, "is_cancelled", False):
                raise CancelledError("操作已取消")

            mem = get_memory_snapshot()
            if mem.available and mem.pressure_level in ("high", "critical"):
                evicted_mem = await self._evict_one_idle_browser()
                if evicted_mem is not None:
                    continue
                if mem.pressure_level == "critical":
                    if time.monotonic() >= deadline:
                        avail_mb = mem.available_bytes / (1024 * 1024)
                        raise BrowserPoolFullError(
                            f"容器可用内存已达临界水位 ({mem.usage_percent:.0f}%，"
                            f"剩余 {avail_mb:.0f} MB)，暂无法启动新浏览器；"
                            f"请等待当前任务结束或关闭不需要的浏览器",
                            error_code="memory_pressure",
                        )
                    await _wait_slot_step(0.5)
                    continue

            max_browsers = self._get_max_concurrent_browsers()
            reserved = False
            in_use = 0
            with self._state_lock:
                if profile_id in self._instances or profile_id in self._launching_profiles:
                    raise RuntimeError(f"Profile {profile_id} 已在运行中")
                in_use = len(self._instances) + len(self._launching_profiles)
                if max_browsers <= 0 or in_use < max_browsers:
                    self._launching_profiles.add(profile_id)
                    try:
                        reserved_port = self._allocate_port()
                    except Exception:
                        self._launching_profiles.discard(profile_id)
                        raise
                    reserved = True
            if reserved:
                break

            evicted = await self._evict_one_idle_browser()
            if evicted is not None:
                continue

            if time.monotonic() >= deadline:
                raise BrowserPoolFullError(
                    f"浏览器并发数已达上限 ({in_use}/{max_browsers})，"
                    f"当前所有实例都在执行任务或等待人工验证，请稍候或在系统设置中调高上限",
                    error_code="browser_pool_full",
                )
            await _wait_slot_step(0.5)

        assert reserved_port is not None
        try:
            if cancel_token is not None and getattr(cancel_token, "is_cancelled", False):
                raise CancelledError("操作已取消")
            data_dir = self._get_data_dir(profile_id, account_email)
            # 桌面人工验证依赖有头 Chrome 的真实窗口与图形栈。桌面模式忽略
            # “无头模式”运行时开关，避免同一账号在登录/验证期间切换浏览器指纹。
            use_headless = (
                False
                if platform_paths.desktop_enabled()
                else (headless if headless is not None else self._is_headless_mode())
            )
            co = build_chromium_options(
                reserved_port,
                data_dir,
                profile,
                headless=use_headless,
            )
            timezone = (getattr(profile, "timezone", "") or "").strip()
            hidden_headed_launched = False
            if (
                platform_paths.desktop_enabled()
                and sys.platform == "darwin"
                and not use_headless
            ):
                try:
                    from services.desktop_browser_launcher import (
                        launch_hidden_headed_browser,
                        terminate_browser_processes,
                    )

                    hidden_headed_launched = launch_hidden_headed_browser(
                        co,
                        reserved_port,
                    )
                    if not hidden_headed_launched:
                        raise RuntimeError(
                            "当前 macOS 浏览器不是可隐藏的 .app 结构，或隐藏启动条件未满足"
                        )
                except Exception as exc:
                    terminate_browser_processes(data_dir)
                    logger.error(
                        "[browser] 隐藏有头 Chrome 启动失败，已拒绝弹出独立窗口 (profile_id=%s): %s",
                        profile_id,
                        exc,
                    )
                    raise RuntimeError(
                        "macOS 桌面端无法在后台隐藏启动有头浏览器；请确认 AccOps 安装包完整"
                        "（内置指纹浏览器内核）并检查自动化权限，然后重试"
                    ) from exc

            def _launch_sync():
                created_page = WebPage(chromium_options=co)
                if timezone:
                    try:
                        created_page.run_cdp("Emulation.setTimezoneOverride", timezoneId=timezone)
                    except Exception as exc:
                        logger.debug("设置浏览器时区覆盖失败 (%s): %s", timezone, exc)
                launched_pid = None
                try:
                    launched_pid = created_page.process_id
                except Exception:
                    launched_pid = None
                if launched_pid:
                    set_process_tree_oom_score_adj(launched_pid, CHROMIUM_OOM_SCORE_ADJ)
                return created_page, launched_pid

            try:
                page, launched_pid = await asyncio.to_thread(_launch_sync)
            except Exception:
                if hidden_headed_launched:
                    from services.desktop_browser_launcher import (
                        terminate_browser_processes,
                    )

                    terminate_browser_processes(data_dir)
                raise
            if cancel_token is not None and getattr(cancel_token, "is_cancelled", False):
                try:
                    await asyncio.to_thread(page.quit)
                except Exception:
                    pass
                if launched_pid:
                    self._terminate_process_tree(launched_pid)
                raise CancelledError("操作已取消")
            now = time.time()
            instance = BrowserInstance(
                profile_id=profile_id,
                page=page,
                data_dir=str(data_dir),
                account_id=account_id,
                pid=launched_pid,
                port=reserved_port,
                state="idle",
                created_at=now,
                last_active_at=now,
            )
            with self._state_lock:
                self._launching_profiles.discard(profile_id)
                self._instances[profile_id] = instance
            logger.info(
                "Browser launched: profile_id=%s, pid=%s, port=%s",
                profile_id,
                launched_pid,
                reserved_port,
            )
            return instance
        except Exception:
            with self._state_lock:
                self._launching_profiles.discard(profile_id)
                self._allocated_ports.discard(reserved_port)
            raise

    def focus_window(self, profile_id: int, *, only_if_needed: bool = False) -> bool:
        """将指定 profile 的浏览器窗口置顶聚焦，便于在 noVNC 远程桌面中操作。

        only_if_needed=True 时，如果目标 profile 的某个可见窗口已经处于前台，就
        不再重复发送 windowactivate，避免远程桌面焦点保护任务打断用户正在进行的
        输入；其他并发浏览器抢占焦点后，该参数仍会执行恢复。
        """
        with self._focus_lock:
            return self._focus_window_locked(profile_id, only_if_needed=only_if_needed)

    def _focus_window_locked(self, profile_id: int, *, only_if_needed: bool) -> bool:
        if not self.is_running(profile_id):
            return False
        with self._state_lock:
            instance = self._instances.get(profile_id)
        if not instance or not instance.page:
            return False
        self.touch_activity(profile_id)
        page = self._ensure_live_page(instance)
        if not page:
            return False

        auth_popup_tab = None
        if hasattr(page, "get_tabs"):
            try:
                main_tab_id = getattr(page, "tab_id", None)
                for tab in page.get_tabs():
                    if main_tab_id and getattr(tab, "tab_id", None) == main_tab_id:
                        continue
                    tab_url = ""
                    try:
                        tab_url = str(getattr(tab, "url", "") or "").casefold()
                    except Exception:
                        tab_url = ""
                    if "accounts.google.com" in tab_url:
                        auth_popup_tab = tab
                        break
            except Exception as exc:
                logger.debug("扫描认证弹窗 tab 失败 (profile_id=%s): %s", profile_id, exc)

        focused = False
        pid = self._instance_pid(instance)
        macos = sys.platform == "darwin"
        already_frontmost = False
        if macos and pid and only_if_needed:
            already_frontmost = self._macos_frontmost_pid() == pid
            if already_frontmost:
                focused = True
        # keeper 模式下认证弹窗已存在时只置顶弹窗，避免每个复核周期先切回主窗口
        # 再切回弹窗造成画面闪烁；首次打开仍按“主窗口 -> 认证弹窗”完整置顶。
        if (
            (auth_popup_tab is None or not only_if_needed)
            and not (macos and pid and already_frontmost)
        ):
            try:
                page.run_cdp("Page.bringToFront")
                focused = True
            except Exception as exc:
                logger.debug("CDP Page.bringToFront 失败 (profile_id=%s): %s", profile_id, exc)

        if pid and not macos and shutil.which("xdotool"):
            try:
                res = subprocess.run(
                    ["xdotool", "search", "--onlyvisible", "--pid", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                window_ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                if not window_ids:
                    res = subprocess.run(
                        ["xdotool", "search", "--pid", str(pid)],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                    window_ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                if window_ids:
                    should_activate = True
                    if only_if_needed:
                        active_res = subprocess.run(
                            ["xdotool", "getactivewindow"],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                        )
                        active_window = active_res.stdout.strip()
                        should_activate = active_res.returncode != 0 or active_window not in window_ids
                    if should_activate:
                        target_window = window_ids[-1]
                        subprocess.run(
                            ["xdotool", "windowraise", target_window],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                        )
                        activation = subprocess.run(
                            ["xdotool", "windowactivate", "--sync", target_window],
                            capture_output=True,
                            text=True,
                            timeout=3,
                            check=False,
                        )
                        focused = activation.returncode == 0 or focused
                    else:
                        focused = True
            except Exception as exc:
                logger.debug("xdotool 激活窗口失败 (profile_id=%s, pid=%s): %s", profile_id, pid, exc)

        # 若当前打开着 Google 重验证弹窗，最后将其置顶，防止被主窗口遮挡在后面
        if auth_popup_tab is not None and hasattr(auth_popup_tab, "run_cdp"):
            try:
                auth_popup_tab.run_cdp("Page.bringToFront")
                focused = True
            except Exception as exc:
                logger.debug("置顶认证弹窗失败 (profile_id=%s): %s", profile_id, exc)

        if pid and macos:
            if already_frontmost and only_if_needed:
                focused = True
            else:
                # CDP 只能切换 Chrome 内部 tab；macOS 真正的前台应用必须用
                # NSRunningApplication 激活并按 PID 复核，失败时不能谎报成功。
                focused = self._macos_activate_pid(pid)

        return focused

    def _schedule_post_stop_cleanup(self, profile_id: int, data_dir: str) -> None:
        """浏览器停止后异步延迟清理单个 Profile 缓存（保留 Cookies / 登录态）。"""
        if not data_dir or not self._is_auto_clean_enabled():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def _runner() -> None:
            try:
                if POST_STOP_CLEAN_DELAY_SECONDS > 0:
                    await asyncio.sleep(POST_STOP_CLEAN_DELAY_SECONDS)
                freed = await asyncio.to_thread(
                    self.clean_profile_cache,
                    profile_id,
                    data_dir=data_dir,
                )
                if freed > 0:
                    from services.storage_maintenance import storage_maintenance

                    storage_maintenance.record_cleanup(
                        {
                            "freed_bytes": freed,
                            "cleaned_count": 1,
                            "removed_orphans": 0,
                            "cleaned_logs": 0,
                            "pruned_dead": 0,
                        },
                        trigger="browser_stop",
                    )
            except asyncio.CancelledError:
                return
            except Exception as exc:
                logger.warning(
                    "[browser] 浏览器停止后自动清缓存失败 (profile_id=%s): %s",
                    profile_id,
                    exc,
                )

        task = loop.create_task(_runner(), name=f"accops-post-stop-clean-{profile_id}")
        self._post_stop_tasks.add(task)
        task.add_done_callback(self._post_stop_tasks.discard)

    async def stop(
        self,
        profile_id: int,
        *,
        auto_clean: bool = True,
        save_cookies: bool = False,
        clear_account_job: bool = True,
    ) -> None:
        """停止浏览器实例（先 CDP 优雅退出，超时或残留则对整棵 Chromium 进程树 SIGTERM/SIGKILL 兜底）。"""
        with self._state_lock:
            instance = self._instances.get(profile_id)
        if not instance:
            raise RuntimeError(f"Profile {profile_id} 未在运行")

        if save_cookies:
            await asyncio.to_thread(self._save_instance_cookies_best_effort, instance)

        with self._state_lock:
            instance = self._instances.pop(profile_id, None)
            if instance is not None:
                clear_guide_form_runtime(profile_id)
        if not instance:
            return

        pid = self._instance_pid(instance)
        try:
            if instance.page:
                try:
                    await asyncio.wait_for(
                        asyncio.to_thread(instance.page.quit),
                        timeout=PAGE_QUIT_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    logger.warning(
                        "[browser] page.quit() 超时 (profile_id=%s, pid=%s)，转入进程树强杀兜底",
                        profile_id,
                        pid,
                    )
                except Exception as e:
                    logger.warning(f"Error closing browser: {e}")

            if pid and self._process_alive(pid):
                term_res = await asyncio.to_thread(self._terminate_process_tree, pid)
                if term_res.get("killed_pids") or term_res.get("remaining_pids"):
                    logger.info(
                        "[browser] 进程树兜底回收完成 (profile_id=%s, pid=%s): %s",
                        profile_id,
                        pid,
                        term_res,
                    )
        finally:
            reap_child_pid(pid)
            self._release_port(instance.port)

        if clear_account_job:
            self._clear_account_job(instance.account_id)

        logger.info(f"Browser stopped: profile_id={profile_id}")
        if auto_clean:
            self._schedule_post_stop_cleanup(profile_id, instance.data_dir)

    async def stop_all(self) -> None:
        for task in list(self._post_stop_tasks):
            task.cancel()
        self._post_stop_tasks.clear()
        with self._state_lock:
            profile_ids = list(self._instances.keys())
        for profile_id in profile_ids:
            try:
                await self.stop(profile_id, auto_clean=False)
            except Exception as e:
                logger.warning(f"Error stopping profile {profile_id}: {e}")

    def get_status(self, profile_id: int) -> dict:
        """查询浏览器运行状态

        副作用: 走 is_running 探活, 命中僵尸 instance 时会顺带清理记录。
        从用户视角无害 (清理本应清理的脏数据), 但严格 REST 风格下 GET 应幂等。
        """
        if not self.is_running(profile_id):
            return {"status": "stopped", "profile_id": profile_id}
        with self._state_lock:
            inst = self._instances.get(profile_id)
            state = inst.state if inst else "idle"
            manual_reason = inst.manual_reason if inst else ""
        return {
            "status": "running",
            "profile_id": profile_id,
            "state": state,
            "manual_reason": manual_reason,
        }

    def get_instance(self, profile_id: int) -> BrowserInstance | None:
        with self._state_lock:
            return self._instances.get(profile_id)

    @staticmethod
    def _is_page_tab_alive(page) -> bool:
        """快速判断 page 当前绑定的标签页是否仍然存活可用。"""
        if page is None:
            return False
        if is_page_tab_dead(page):
            return False
        if hasattr(page, "url"):
            try:
                _ = page.url
            except Exception as exc:
                if is_disconnected_error(exc):
                    return False
        return True

    @staticmethod
    def _activate_best_cdp_tab(port: int, last_action: str = "") -> str | None:
        """通过本地 CDP HTTP 选出最关键的存活标签页并激活置前。"""
        tabs = fetch_cdp_tabs(port)
        if tabs is None:
            return None
        if not tabs:
            try:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{int(port)}/json/new?about:blank",
                    method="PUT",
                )
                with urllib.request.urlopen(req, timeout=1.0):
                    pass
                tabs = fetch_cdp_tabs(port) or []
            except Exception:
                return None
        best = select_primary_tab(tabs, last_action=last_action)
        if best is None or not best.tab_id:
            return None
        try:
            with urllib.request.urlopen(
                f"http://127.0.0.1:{int(port)}/json/activate/{best.tab_id}",
                timeout=0.8,
            ):
                pass
        except Exception as exc:
            logger.debug("[browser] CDP 激活目标标签失败 (port=%s, tab=%s): %s", port, best.tab_id, exc)
        return best.tab_id

    @staticmethod
    def _connect_page_on_port(port: int, old_page=None):
        """清理旧 DrissionPage 缓存引用并在同一调试端口上重连到存活标签页。"""
        from DrissionPage import ChromiumPage

        old_browser = getattr(old_page, "_browser", None) or getattr(old_page, "browser", None)
        old_browser_id = getattr(old_browser, "id", None)
        if old_page is not None and hasattr(old_page, "disconnect"):
            try:
                old_page.disconnect()
            except Exception:
                pass

        target_addr = f"127.0.0.1:{int(port)}"
        for key in list(ChromiumPage._PAGES.keys()):
            cached = ChromiumPage._PAGES.get(key)
            cached_browser = getattr(cached, "_browser", None)
            if key == old_browser_id or getattr(cached_browser, "address", None) == target_addr:
                ChromiumPage._PAGES.pop(key, None)

        co = ChromiumOptions().set_local_port(int(port))
        return WebPage(chromium_options=co)

    def _ensure_live_page(self, instance: BrowserInstance | None):
        """确保 instance.page 绑定到存活标签页；若旧 Tab 已关闭则自动重绑到当前存活 Tab。"""
        if instance is None or instance.page is None:
            return None
        if self._is_page_tab_alive(instance.page):
            return instance.page
        if not instance.port or not self._check_alive(instance):
            return instance.page

        logger.warning(
            "[browser] 检测到旧标签页已关闭/断连，尝试自动重绑存活标签页 (profile_id=%s, port=%s)",
            instance.profile_id,
            instance.port,
        )
        try:
            self._activate_best_cdp_tab(instance.port, instance.last_action)
            new_page = self._connect_page_on_port(instance.port, old_page=instance.page)
            new_pid = None
            try:
                new_pid = getattr(new_page, "process_id", None)
            except Exception:
                new_pid = None
            with self._state_lock:
                if self._instances.get(instance.profile_id) is instance:
                    instance.page = new_page
                    if new_pid:
                        instance.pid = new_pid
            new_url = ""
            try:
                new_url = _sanitize_url_for_display(str(getattr(new_page, "url", "") or ""))
            except Exception:
                new_url = ""
            logger.info(
                "[browser] 自动重绑存活标签页成功 (profile_id=%s, port=%s, tab_id=%s, url=%s)",
                instance.profile_id,
                instance.port,
                getattr(new_page, "tab_id", ""),
                new_url,
            )
            return new_page
        except Exception as exc:
            logger.warning(
                "[browser] 自动重绑存活标签页失败 (profile_id=%s, port=%s): %s",
                instance.profile_id,
                instance.port,
                exc,
            )
            return instance.page

    def get_page(self, profile_id: int):
        with self._state_lock:
            instance = self._instances.get(profile_id)
        if not instance:
            return None
        return self._ensure_live_page(instance)

    def inspect_page_state(self, profile_id: int) -> dict[str, Any]:
        """实时识别指定 profile 浏览器的当前页面与所处业务流程（只读、零副作用）。"""
        running = self.is_running(profile_id)
        with self._state_lock:
            inst = self._instances.get(profile_id) if running else None
            account_id = inst.account_id if inst else None
            port = inst.port if inst else None
            page = inst.page if inst else None
            last_action = inst.last_action if inst else ""
            browser_state = inst.state if inst else "stopped"
            manual_reason = inst.manual_reason if inst else ""
        state = inspect_browser_instance(
            profile_id=profile_id,
            account_id=account_id,
            port=port,
            page=page,
            last_action=last_action,
            running=bool(running and inst is not None),
            browser_state=browser_state if (running and inst is not None) else "",
        )
        payload = state.to_dict()
        payload["browser_state"] = browser_state if (running and inst is not None) else "stopped"
        payload["manual_reason"] = manual_reason if (running and inst is not None) else ""
        return payload

    def inspect_page_state_by_account(self, account_id: int) -> dict[str, Any]:
        """按 account_id 实时识别运行中浏览器的当前页面与所处业务流程。"""
        matched_profile_id: int | None = None
        with self._state_lock:
            candidates = [
                pid
                for pid, inst in self._instances.items()
                if inst.account_id == account_id
            ]
        for pid in candidates:
            if self.is_running(pid):
                matched_profile_id = pid
                break
        if matched_profile_id is not None:
            return self.inspect_page_state(matched_profile_id)
        state = inspect_browser_instance(
            profile_id=None,
            account_id=account_id,
            port=None,
            page=None,
            last_action="",
            running=False,
            browser_state="",
        )
        payload = state.to_dict()
        payload["browser_state"] = "stopped"
        payload["manual_reason"] = ""
        return payload

    def inspect_guide_form(self, profile_id: int) -> dict[str, Any]:
        """返回当前 profile 可用的结构化补填表单，不包含用户或页面已有值。"""
        if not self.is_running(profile_id):
            return {
                "running": False,
                "profile_id": profile_id,
                "browser_state": "stopped",
                "manual_reason": "",
                "guide_form": None,
            }
        state = self.inspect_page_state(profile_id)
        return {
            "running": bool(state.get("running")),
            "profile_id": profile_id,
            "browser_state": state.get("browser_state", ""),
            "manual_reason": state.get("manual_reason", ""),
            "guide_form": state.get("guide_form"),
        }

    def submit_guide_form(
        self,
        profile_id: int,
        *,
        step_key: str,
        values: dict[str, str],
        submit: bool = True,
    ) -> dict[str, Any]:
        """把人工补填值直接写入当前页面；值不持久化、不进入日志。"""
        if not self.is_running(profile_id):
            raise GuideFormError(
                "浏览器当前未运行",
                code="browser_not_running",
                status_code=409,
            )
        with self._state_lock:
            inst = self._instances.get(profile_id)
            if inst is None:
                raise GuideFormError(
                    "浏览器当前未运行",
                    code="browser_not_running",
                    status_code=409,
                )
            port = inst.port
            last_action = inst.last_action
            browser_state = inst.state
            account_id = inst.account_id
            page = inst.page
            target_id = str(getattr(page, "tab_id", "") or "")
        state = inspect_browser_instance(
            profile_id=profile_id,
            account_id=account_id,
            port=port,
            page=page,
            last_action=last_action,
            running=True,
            browser_state=browser_state,
        )
        if state.stage in ("abandoned", "recaptcha", "manual_verify"):
            raise GuideFormError(
                "当前是人机验证或账号状态关卡，请使用人工接管入口",
                code="form_not_active",
                status_code=409,
            )
        if state.guide_form is None:
            raise GuideFormError(
                "当前页面没有可补填字段",
                code="form_not_found",
                status_code=409,
            )
        if state.active_tab_id:
            target_id = state.active_tab_id
        return submit_browser_guide_form(
            port,
            profile_id=profile_id,
            target_id=target_id,
            last_action=last_action,
            browser_state=browser_state,
            step_key=step_key,
            values=values,
            submit=submit,
        )

    def get_cookies(self, profile_id: int) -> dict[str, str]:
        """从浏览器实例提取 Google 域的 cookies

        优先使用 myaccount.google.com 域的 cookie 值 (FamilyAPI 需要),
        其次 accounts.google.com, 再次 .google.com。
        同名 cookie 高优先级域覆盖低优先级域。
        """
        with self._state_lock:
            instance = self._instances.get(profile_id)
        if not instance or not instance.page:
            return {}
        page = self._ensure_live_page(instance)
        if not page:
            return {}

        def _domain_priority(domain: str) -> int:
            if "myaccount.google" in domain:
                return 3
            if "accounts.google" in domain:
                return 2
            if domain.endswith(".google.com") or domain == ".google.com":
                return 1
            return 0

        cookies = {}
        priorities = {}
        for c in page.cookies(all_domains=True):
            if isinstance(c, dict):
                name, value, domain = c.get("name") or "", c.get("value") or "", c.get("domain") or ""
            else:
                name, value, domain = str(c.name), str(c.value), str(getattr(c, "domain", ""))

            if "google" not in domain:
                continue

            p = _domain_priority(domain)
            if p >= priorities.get(name, -1):
                cookies[name] = value
                priorities[name] = p

        return cookies

    async def run_in_browser_thread(self, profile_id: int, fn, *args):
        """DrissionPage 不需要线程隔离, 直接执行"""
        return fn(*args)

    def delete_profile_data(self, profile_id: int) -> None:
        """删除 profile 对应的浏览器数据目录"""
        if self.is_running(profile_id):
            raise RuntimeError(f"Profile {profile_id} 正在运行, 请先停止")

        with self._storage_lock:
            mapping = self._load_mapping()
            key = str(profile_id)
            dir_name = mapping.get(key)
            if dir_name:
                data_dir = PROFILES_DIR / dir_name
                if data_dir.exists():
                    shutil.rmtree(data_dir)
                    logger.info(f"Profile data deleted: {data_dir}")
                del mapping[key]
                self._save_mapping(mapping)

    # ── 存储分析与清理 ────────────────────────────────────

    # 黑名单: 明确可安全删除的文件和目录，不影响浏览器启动和登录态
    CLEANABLE_TOP_DIRS: list[str] = [
        "optimization_guide_model_store",
        "component_crx_cache",
        "extensions_crx_cache",
        "WasmTtsEngine",
        "Safe Browsing",
        "GraphiteDawnCache",
        "ShaderCache",
        "GrShaderCache",
        "DawnGraphiteCache",
        "SSLErrorAssistant",
        "ZxcvbnData",
        "CertificateRevocation",
        "PKIMetadata",
        "OriginTrials",
        "OptimizationHints",
        "SafetyTips",
        "TrustTokenKeyCommitments",
        "PrivacySandboxAttestationsPreloaded",
        "RecoveryImproved",
        "segmentation_platform",
        "Subresource Filter",
        "ActorSafetyLists",
        "WidevineCdm",
        "Crowd Deny",
        "MEIPreload",
        "FileTypePolicies",
        "CaptchaProviders",
        "AmountExtractionHeuristicRegexes",
        "FirstPartySetsPreloaded",
        "OnDeviceHeadSuggestModel",
        "Variations",
        "BrowserMetrics",
        "GPUPersistentCache",
        "NativeMessagingHosts",
    ]
    CLEANABLE_TOP_FILES: list[str] = [
        "BrowserMetrics-spare.pma",
        "first_party_sets.db",
        "first_party_sets.db-journal",
        "ChromeFeatureState",
        "VariationsSeedV2",
        "VariationsSafeSeedV2",
        ".DS_Store",
    ]
    CLEANABLE_DEFAULT_DIRS: list[str] = [
        "Cache",
        "Code Cache",
        "Service Worker",
        "GPUCache",
        "DawnWebGPUCache",
        "DawnGraphiteCache",
        "GrShaderCache",
        "ShaderCache",
        "blob_storage",
        "File System",
        "Storage",
        "Sessions",
        "Web Applications",
        "Shared Dictionary",
        "shared_proto_db",
        "AutofillAiModelCache",
        "Segmentation Platform",
        "PersistentOriginTrials",
        "Feature Engagement Tracker",
        "Download Service",
        "Extensions",
        "Extension State",
        "Extension Rules",
        "Extension Scripts",
        "WebStorage",
        "IndexedDB",
        "Sync Data",
        "Search Logos",
        "GCM Store",
        "Site Characteristics Database",
        "Collaboration",
        "DataSharing",
        "Accounts",
        "image_cache",
        "optimization_guide_hint_cache_store",
        "VideoDecodeStats",
    ]
    CLEANABLE_DEFAULT_FILES: list[str] = [
        "History", "History-journal",
        "Favicons", "Favicons-journal",
        "Web Data", "Web Data-journal",
        "Account Web Data", "Account Web Data-journal",
        "Affiliation Database", "Affiliation Database-journal",
        "Network Action Predictor", "Network Action Predictor-journal",
        "Reporting and NEL", "Reporting and NEL-journal",
        "Trust Tokens", "Trust Tokens-journal",
        "DIPS",
        "BrowsingTopicsSiteData", "BrowsingTopicsSiteData-journal",
        "BrowsingTopicsState",
        "Top Sites", "Top Sites-journal",
        "Shortcuts", "Shortcuts-journal",
        "ServerCertificate",
        "Safe Browsing Cookies", "Safe Browsing Cookies-journal",
        "heavy_ad_intervention_opt_out.db",
        "MediaDeviceSalts",
        "SharedStorage",
        "BookmarkMergedSurfaceOrdering",
        "ClientCertificates",
        "commerce_subscription_db",
        "discount_infos_db",
        "discounts_db",
        "chrome_cart_db",
        "engine_allowlist.bf",
        "parcel_tracking_db",
        "BudgetDatabase",
        ".DS_Store",
    ]

    @staticmethod
    def _dir_size_bytes(path: Path) -> int:
        """递归计算目录大小（字节）"""
        total = 0
        try:
            for entry in path.rglob("*"):
                if entry.is_file():
                    try:
                        total += entry.stat().st_size
                    except OSError:
                        pass
        except OSError:
            pass
        return total

    def _iter_cleanable_dirs(self, profile_dir: Path):
        """枚举一个 profile 下所有可清理的目录"""
        for name in self.CLEANABLE_TOP_DIRS:
            d = profile_dir / name
            if d.exists():
                yield d
        default_dir = profile_dir / "Default"
        if default_dir.exists():
            for name in self.CLEANABLE_DEFAULT_DIRS:
                d = default_dir / name
                if d.exists():
                    yield d

    def _iter_cleanable_files(self, profile_dir: Path):
        """枚举一个 profile 下所有可清理的文件"""
        for name in self.CLEANABLE_TOP_FILES:
            f = profile_dir / name
            if f.exists():
                yield f
        default_dir = profile_dir / "Default"
        if default_dir.exists():
            for name in self.CLEANABLE_DEFAULT_FILES:
                f = default_dir / name
                if f.exists():
                    yield f

    @staticmethod
    def _latest_mtime(path: Path) -> float:
        """返回目录本身及浅层条目的最新修改时间戳，避免误判近期写入的目录。"""
        latest = 0.0
        try:
            latest = max(latest, path.stat().st_mtime)
            for entry in path.iterdir():
                try:
                    latest = max(latest, entry.stat().st_mtime)
                except OSError:
                    pass
            default_dir = path / "Default"
            if default_dir.is_dir():
                latest = max(latest, default_dir.stat().st_mtime)
                for entry in default_dir.iterdir():
                    try:
                        latest = max(latest, entry.stat().st_mtime)
                    except OSError:
                        pass
        except OSError:
            pass
        return latest

    @staticmethod
    def _parse_profile_id(raw_pid: str | None) -> int | None:
        if raw_pid is None:
            return None
        try:
            return int(raw_pid)
        except (TypeError, ValueError):
            return None

    def _iter_cleanable_entries(self, profile_dir: Path):
        """枚举一个 profile 下所有可清理路径（按实际类型兼容文件/目录差异）。"""
        seen: set[Path] = set()
        for entry in (*self._iter_cleanable_dirs(profile_dir), *self._iter_cleanable_files(profile_dir)):
            if entry not in seen:
                seen.add(entry)
                yield entry

    def _entry_size_bytes(self, entry: Path) -> int:
        try:
            if entry.is_dir() and not entry.is_symlink():
                return self._dir_size_bytes(entry)
            return entry.stat().st_size
        except OSError:
            return 0

    def _clean_profile_dir_caches(self, profile_dir: Path) -> int:
        """清理单个未运行 profile 目录下的 Chromium 缓存（保留 cookies/登录态）。"""
        freed = 0
        for entry in self._iter_cleanable_entries(profile_dir):
            size = self._entry_size_bytes(entry)
            try:
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
                freed += size
            except OSError as e:
                logger.warning(f"清理 {entry} 失败: {e}")
        return freed

    def clean_profile_cache(
        self,
        profile_id: int,
        *,
        data_dir: str | Path | None = None,
    ) -> int:
        """安全清理单个未运行 profile 的缓存，返回释放字节数。"""
        if self.is_running(profile_id):
            return 0
        with self._storage_lock:
            if self.is_running(profile_id):
                return 0
            target = Path(data_dir) if data_dir else None
            if target is None:
                mapping = self._load_mapping()
                dir_name = mapping.get(str(profile_id))
                if dir_name:
                    target = PROFILES_DIR / dir_name
            if target is None or not target.is_dir():
                return 0
            freed = self._clean_profile_dir_caches(target)
            if freed > 0:
                logger.info(
                    "[browser] 自动清理 profile=%s 缓存完成，释放 %.1f KB",
                    profile_id,
                    freed / 1024,
                )
            return freed

    @staticmethod
    def _get_automation_logs_stats(
        *,
        log_retention_days: int = LOG_RETENTION_DAYS,
        now_ts: float | None = None,
    ) -> tuple[int, int]:
        """统计 `.automation_logs` 总大小及超过保留天数的可清理大小。"""
        if not AUTOMATION_LOGS_DIR.exists():
            return 0, 0
        now = time.time() if now_ts is None else now_ts
        cutoff = now - max(0, log_retention_days) * 86400
        total = 0
        expired = 0
        try:
            for entry in AUTOMATION_LOGS_DIR.rglob("*"):
                if not entry.is_file():
                    continue
                try:
                    st = entry.stat()
                    total += st.st_size
                    if st.st_mtime <= cutoff:
                        expired += st.st_size
                except OSError:
                    pass
        except OSError:
            pass
        return total, expired

    @staticmethod
    def clean_expired_logs(
        *,
        log_retention_days: int = LOG_RETENTION_DAYS,
        now_ts: float | None = None,
    ) -> tuple[int, int]:
        """清理 `.automation_logs` 中超过保留天数的文件，返回 (清理文件数, 释放字节数)。"""
        if not AUTOMATION_LOGS_DIR.exists():
            return 0, 0
        now = time.time() if now_ts is None else now_ts
        cutoff = now - max(0, log_retention_days) * 86400
        removed_files = 0
        freed_bytes = 0
        try:
            entries = list(AUTOMATION_LOGS_DIR.rglob("*"))
        except OSError:
            return 0, 0

        for entry in entries:
            if not entry.is_file():
                continue
            try:
                st = entry.stat()
                if st.st_mtime <= cutoff:
                    size = st.st_size
                    entry.unlink()
                    removed_files += 1
                    freed_bytes += size
            except OSError as e:
                logger.warning("清理过期日志 %s 失败: %s", entry, e)

        # 清理空子目录（由深到浅）
        dirs = sorted(
            (e for e in entries if e.is_dir()),
            key=lambda p: len(p.parts),
            reverse=True,
        )
        for d in dirs:
            try:
                if d.exists() and not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass

        return removed_files, freed_bytes

    def _running_dir_names(self, mapping: dict[str, str]) -> set[str]:
        running_dirs: set[str] = set()
        for pid, inst in self._instances.items():
            dir_name = mapping.get(str(pid))
            if dir_name:
                running_dirs.add(dir_name)
            if inst.data_dir:
                running_dirs.add(Path(inst.data_dir).name)
        return running_dirs

    def get_storage_stats(
        self,
        *,
        active_profile_ids: set[int] | None = None,
        log_retention_days: int = LOG_RETENTION_DAYS,
    ) -> dict:
        """获取浏览器 profile 存储统计（含孤儿目录与过期日志信息）。"""
        logs_bytes, expired_logs_bytes = self._get_automation_logs_stats(
            log_retention_days=log_retention_days,
        )
        if not PROFILES_DIR.exists():
            return {
                "total_bytes": logs_bytes,
                "profile_count": 0,
                "cleanable_bytes": 0,
                "orphan_count": 0,
                "orphan_bytes": 0,
                "logs_bytes": logs_bytes,
                "expired_logs_bytes": expired_logs_bytes,
                "profiles": [],
            }

        mapping = self._load_mapping()
        running_dirs = self._running_dir_names(mapping)

        # 反转 mapping: dir_name -> profile_id
        dir_to_pid = {v: k for k, v in mapping.items()}

        total_bytes = 0
        cleanable_bytes = 0
        orphan_count = 0
        orphan_bytes = 0
        profiles_info: list[dict] = []

        for child in sorted(PROFILES_DIR.iterdir()):
            if not child.is_dir() or child.is_symlink() or child.name.startswith("."):
                continue
            size = self._dir_size_bytes(child)
            total_bytes += size

            pid = self._parse_profile_id(dir_to_pid.get(child.name))
            is_orphan = (
                active_profile_ids is not None
                and child.name not in running_dirs
                and (pid is None or pid not in active_profile_ids)
            )

            if is_orphan:
                orphan_count += 1
                orphan_bytes += size
                cache_size = size
            else:
                cache_size = sum(
                    self._entry_size_bytes(entry)
                    for entry in self._iter_cleanable_entries(child)
                )
                cleanable_bytes += cache_size

            profiles_info.append({
                "dir_name": child.name,
                "profile_id": pid,
                "total_bytes": size,
                "cache_bytes": cache_size,
                "is_orphan": is_orphan,
            })

        # 按大小降序
        profiles_info.sort(key=lambda p: p["total_bytes"], reverse=True)

        return {
            "total_bytes": total_bytes + logs_bytes,
            "profile_count": len(profiles_info),
            "cleanable_bytes": cleanable_bytes,
            "orphan_count": orphan_count,
            "orphan_bytes": orphan_bytes,
            "logs_bytes": logs_bytes,
            "expired_logs_bytes": expired_logs_bytes,
            "profiles": profiles_info,
        }

    def clean_all_caches(
        self,
        *,
        active_profile_ids: set[int] | None = None,
        clean_orphans: bool = True,
        orphan_grace_seconds: float = ORPHAN_GRACE_SECONDS,
        clean_logs: bool = True,
        log_retention_days: int = LOG_RETENTION_DAYS,
    ) -> dict:
        """清理所有未运行 profile 的缓存，并按需回收孤儿目录与过期日志（保留登录态）。"""
        with self._storage_lock:
            # 先剔除僵尸 instance, 避免桌面手动关闭的浏览器仍占着 "运行中" 名额
            pruned_dead = self.prune_dead_instances()
            mapping = self._load_mapping()
            running_dirs = self._running_dir_names(mapping)
            dir_to_pid = {v: k for k, v in mapping.items()}

            cache_freed_bytes = 0
            orphan_freed_bytes = 0
            cleaned_count = 0
            removed_orphans = 0
            skipped_running = 0
            now = time.time()
            removed_dir_names: set[str] = set()

            if PROFILES_DIR.exists():
                for child in sorted(PROFILES_DIR.iterdir()):
                    if not child.is_dir() or child.is_symlink() or child.name.startswith("."):
                        continue

                    if child.name in running_dirs:
                        skipped_running += 1
                        continue

                    pid = self._parse_profile_id(dir_to_pid.get(child.name))
                    is_orphan = (
                        clean_orphans
                        and active_profile_ids is not None
                        and (pid is None or pid not in active_profile_ids)
                    )
                    if is_orphan:
                        age = now - self._latest_mtime(child)
                        if age >= max(0.0, orphan_grace_seconds):
                            size = self._dir_size_bytes(child)
                            try:
                                shutil.rmtree(child)
                                orphan_freed_bytes += size
                                removed_orphans += 1
                                removed_dir_names.add(child.name)
                                continue
                            except OSError as e:
                                logger.warning("清理孤儿目录 %s 失败: %s", child, e)
                        else:
                            # 尚在冷静期内，保守跳过
                            continue

                    cache_freed_bytes += self._clean_profile_dir_caches(child)
                    cleaned_count += 1

                # 同步清理 .mapping.json 中已失效的孤儿条目
                if clean_orphans and active_profile_ids is not None and mapping:
                    cleaned_mapping = {
                        k: v
                        for k, v in mapping.items()
                        if v not in removed_dir_names
                        and (
                            self._parse_profile_id(k) in active_profile_ids
                            or v in running_dirs
                            or (PROFILES_DIR / v).exists()
                        )
                    }
                    if cleaned_mapping != mapping:
                        self._save_mapping(cleaned_mapping)

            cleaned_logs = 0
            logs_freed_bytes = 0
            if clean_logs:
                cleaned_logs, logs_freed_bytes = self.clean_expired_logs(
                    log_retention_days=log_retention_days,
                    now_ts=now,
                )

            freed_bytes = cache_freed_bytes + orphan_freed_bytes + logs_freed_bytes
            logger.info(
                "存储清理完成: 清理 %d 个 profile, 回收 %d 个孤儿目录, 清理 %d 个过期日志, "
                "剔除 %d 个僵尸记录, 释放 %.2f MB",
                cleaned_count,
                removed_orphans,
                cleaned_logs,
                len(pruned_dead),
                freed_bytes / 1024 / 1024,
            )

            return {
                "cleaned_count": cleaned_count,
                "freed_bytes": freed_bytes,
                "cache_freed_bytes": cache_freed_bytes,
                "orphan_freed_bytes": orphan_freed_bytes,
                "logs_freed_bytes": logs_freed_bytes,
                "removed_orphans": removed_orphans,
                "cleaned_logs": cleaned_logs,
                "skipped_running": skipped_running,
                "pruned_dead": len(pruned_dead),
            }


# 全局单例
browser_manager = BrowserManager()


# ── 登录与 rapt 获取 ─────────────────────────────────────


def _has_password_input(page) -> bool:
    return bool(
        safe_ele(page, SEL_PASSWORD_INPUT, timeout=0.2, retries=1)
        or safe_ele(page, 'input[type="password"]', timeout=0.2, retries=1)
    )


def _wait_for_password_or_blocker(
    page,
    email: str,
    *,
    has_totp: bool,
    timeout: float = 15.0,
    cancel_token=None,
    on_step: Callable[[str, str, str], None] | None = None,
) -> tuple[str, LoginOutcome | None]:
    """邮箱提交后联合等待密码框出现，同时实时识别 reCAPTCHA/报错以便快速失败。

    Returns:
        ("password", None) | ("logged_in", None) | ("blocked", LoginOutcome) | ("timeout", None)
    """
    deadline = time.monotonic() + max(0.0, timeout)
    captcha_solve_attempted = False
    while True:
        if cancel_token:
            cancel_token.check()
        if _wait_for_login_success(page, email, timeout=0):
            return "logged_in", None
        if _has_password_input(page):
            return "password", None

        url, html, text = _page_text_snapshot(page)
        if selection_without_authenticator(page, url, text):
            return "blocked", _selection_no_totp_outcome(url, phase="password")
        diagnosed = diagnose_google_login_state(
            url,
            html,
            text,
            has_totp=has_totp,
            phase="password",
        )
        if diagnosed is not None:
            if diagnosed.error_code == "captcha_required" and not captcha_solve_attempted:
                captcha_solve_attempted = True
                if solve_recaptcha_if_enabled(
                    page,
                    task_label="登录",
                    on_step=on_step,
                    cancel_token=cancel_token,
                ):
                    deadline = max(deadline, time.monotonic() + 15.0)
                    wait_page_stable(page, timeout=5)
                    sleep_active_cancel(0.3, cancel_token)
                    continue
            return "blocked", diagnosed

        if time.monotonic() >= deadline:
            return "timeout", None
        sleep_active_cancel(min(0.4, max(0.0, deadline - time.monotonic())), cancel_token)


def _finish_login_with_diagnosis(
    page,
    email: str,
    totp_secret: str = "",
    *,
    timeout: float = 25.0,
    on_step: Callable[[str, str, str], None] | None = None,
    cancel_token=None,
) -> LoginOutcome:
    """处理密码提交后的二验自动切 2FA / TOTP / Passkey 跳过 / 重定向，并在阻塞时返回明确原因。"""
    def _emit(name: str, status: str, message: str = "") -> None:
        if on_step:
            try:
                on_step(name, status, message)
            except Exception:
                pass

    now_start = time.monotonic()
    deadline = now_start + timeout
    # 等待下一个 TOTP 周期最多需要 ~30 秒，给登录后二验留出足够余量
    max_deadline = now_start + max(timeout, 90.0)
    last_totp_at = 0.0
    last_totp_url = ""
    totp_wrong_retries = 0
    last_try_another_at = 0.0
    last_try_another_url = ""
    try_another_attempts = 0
    selection_try_another_urls: set[str] = set()
    last_select_auth_at = 0.0
    last_select_auth_url = ""
    select_auth_attempts = 0
    last_skip_at = 0.0
    last_skip_url = ""
    skip_attempts_on_url = 0
    captcha_solve_attempted = False
    manual_blocker_since: float | None = None
    manual_blocker: LoginOutcome | None = None
    has_totp = bool(totp_secret)

    while time.monotonic() < deadline:
        if cancel_token:
            cancel_token.check()
        if _wait_for_login_success(page, email, timeout=0):
            return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(safe_url(page)))

        url, html, text = _page_text_snapshot(page)
        url_lower = url.casefold()
        now = time.monotonic()

        if selection_without_authenticator(
            page,
            url,
            text,
            expanded=(
                url_lower in selection_try_another_urls
                or try_another_attempts >= 3
            ),
        ):
            logger.info(
                "验证方式选择页没有 Authenticator/TOTP，判定为废弃号: %s",
                _sanitize_url_for_display(url),
            )
            emit_result = _selection_no_totp_outcome(url, phase="challenge")
            _emit("检查验证方式", "fail", ABANDONED_STOP_MESSAGE)
            return emit_result

        pre_diagnosed = diagnose_google_login_state(
            url,
            html,
            text,
            has_totp=has_totp,
            phase="challenge",
        )
        if pre_diagnosed is not None and pre_diagnosed.error_code == "account_abandoned":
            return pre_diagnosed
        if pre_diagnosed is not None and pre_diagnosed.error_code in {
            "invalid_credentials",
            "captcha_required",
            "login_rejected",
        }:
            if pre_diagnosed.error_code == "captcha_required" and not captcha_solve_attempted:
                captcha_solve_attempted = True
                if solve_recaptcha_if_enabled(
                    page,
                    task_label="登录",
                    on_step=_emit,
                    cancel_token=cancel_token,
                ):
                    deadline = min(max_deadline, max(deadline, time.monotonic() + 25.0))
                    wait_page_stable(page, timeout=5)
                    sleep_active_cancel(0.3, cancel_token)
                    continue
            if (
                pre_diagnosed.error_code == "invalid_credentials"
                and pre_diagnosed.step == "totp"
                and has_totp
            ):
                # 刚提交完验证码后的 2.5 秒内，页面可能仍残留上一次的 "Wrong code" 文案
                if last_totp_at > 0 and now - last_totp_at < 2.5:
                    sleep_active_cancel(0.5, cancel_token)
                    continue
                # Google 拒绝了验证码：不要原样重试，重新计算一个与旧码不同的验证码提交一次
                if totp_wrong_retries < 1:
                    totp_wrong_retries += 1
                    _emit("2FA 验证码校验失败", "info", "等待下一个 TOTP 周期，重新计算新验证码后重试")
                    logger.info(
                        "登录 TOTP 校验失败，重新计算新验证码后重试: %s",
                        _sanitize_url_for_display(url),
                    )
                    deadline = min(max_deadline, max(deadline, time.monotonic() + 45.0))
                    if enter_totp(page, totp_secret, timeout=3):
                        last_totp_at = time.monotonic()
                        last_totp_url = url_lower
                        wait_page_stable(page, timeout=10)
                        continue
            return pre_diagnosed

        # 优先在已配置 TOTP 密钥时自动切换非 2FA 二验 → 选择 Google Authenticator → 提交 6 位验证码
        if has_totp and "challenge" in url_lower:
            if is_selection_challenge_url(url_lower):
                can_select = select_auth_attempts < 3 and (
                    url_lower != last_select_auth_url or now - last_select_auth_at >= 3.0
                )
                if can_select:
                    if select_authenticator_option(page, timeout=2.0):
                        select_auth_attempts += 1
                        last_select_auth_at = time.monotonic()
                        last_select_auth_url = url_lower
                        manual_blocker_since = None
                        manual_blocker = None
                        deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                        _emit("选择 2FA 验证方式", "info", "已选择 Google Authenticator")
                        logger.info("登录选择页已选中 Google Authenticator: %s", _sanitize_url_for_display(url))
                        next_url = safe_url(page)
                        if is_totp_input_page(page, next_url) and enter_totp(page, totp_secret, timeout=3):
                            last_totp_at = time.monotonic()
                            last_totp_url = next_url.casefold()
                            deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                            _emit("提交 2FA 验证码", "ok", "已提交 Google Authenticator 验证码")
                            logger.info("登录 TOTP 已提交: %s", _sanitize_url_for_display(next_url))
                            wait_page_stable(page, timeout=10)
                        continue
                    if (
                        try_another_attempts < 3
                        and url_lower not in selection_try_another_urls
                        and (url_lower != last_try_another_url or now - last_try_another_at >= 3.5)
                    ):
                        if click_try_another_way(page):
                            try_another_attempts += 1
                            last_try_another_at = time.monotonic()
                            last_try_another_url = url_lower
                            selection_try_another_urls.add(url_lower)
                            manual_blocker_since = None
                            manual_blocker = None
                            deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                            _emit("切换 2FA 验证", "info", "当前列表未显示验证器，继续点击 Try another way")
                            logger.info("登录选择页未见 Authenticator，已点击 Try another way (%s)", _sanitize_url_for_display(url))
                            continue

            elif is_switchable_challenge_url(url_lower):
                can_switch = try_another_attempts < 3 and (
                    url_lower != last_try_another_url or now - last_try_another_at >= 3.5
                )
                if can_switch and click_try_another_way(page):
                    try_another_attempts += 1
                    last_try_another_at = time.monotonic()
                    last_try_another_url = url_lower
                    manual_blocker_since = None
                    manual_blocker = None
                    deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                    _emit("切换 2FA 验证", "info", "检测到非 2FA 二次验证，已点击 Try another way")
                    logger.info("非 2FA 二验页已点击 Try another way: %s", _sanitize_url_for_display(url))
                    continue

            elif is_totp_input_page(page, url_lower):
                if url_lower != last_totp_url or now - last_totp_at >= 12.0:
                    if enter_totp(page, totp_secret, timeout=3):
                        last_totp_at = time.monotonic()
                        last_totp_url = url_lower
                        manual_blocker_since = None
                        manual_blocker = None
                        deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                        _emit("提交 2FA 验证码", "ok", "已提交 Google Authenticator 验证码")
                        logger.info("登录 TOTP 已提交: %s", _sanitize_url_for_display(url))
                        wait_page_stable(page, timeout=10)
                        continue

        if url_lower != last_skip_url:
            skip_attempts_on_url = 0
        can_skip = skip_attempts_on_url < 3 and (
            url_lower != last_skip_url or now - last_skip_at >= 2.0
        )
        if can_skip:
            skipped = _click_login_skip(page)
            if skipped:
                skip_attempts_on_url += 1
                last_skip_at = time.monotonic()
                last_skip_url = url_lower
                manual_blocker_since = None
                manual_blocker = None
                deadline = min(max_deadline, max(deadline, time.monotonic() + 12.0))
                _emit("跳过登录后引导页", "info", skipped)
                logger.info("跳过登录中间页按钮: %s (%s)", skipped, _sanitize_url_for_display(url))
                sleep_active_cancel(0.8, cancel_token)
                wait_page_stable(page, timeout=8)
                continue

        # 刚点击完 Try another way 或 Google Authenticator，仍在页面跳转缓冲期内时不提前判阻断
        in_switch_transition = has_totp and (
            (
                last_try_another_at > 0
                and url_lower == last_try_another_url
                and not is_selection_challenge_url(url_lower)
                and try_another_attempts < 3
                and now - last_try_another_at < 3.5
            )
            or (
                last_select_auth_at > 0
                and url_lower == last_select_auth_url
                and select_auth_attempts < 3
                and now - last_select_auth_at < 3.0
            )
        )
        if in_switch_transition:
            sleep_active_cancel(0.5, cancel_token)
            continue

        diagnosed = pre_diagnosed
        if diagnosed is not None:
            # 其他 challenge 给 2.5s 缓冲避开瞬时跳转
            if manual_blocker_since is None or (manual_blocker and manual_blocker.error_code != diagnosed.error_code):
                manual_blocker_since = now
                manual_blocker = diagnosed
            elif now - manual_blocker_since >= 2.5:
                return diagnosed
        else:
            manual_blocker_since = None
            manual_blocker = None

        sleep_active_cancel(0.5, cancel_token)

    if _wait_for_login_success(page, email, timeout=0):
        return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(safe_url(page)))

    url, html, text = _page_text_snapshot(page)
    diagnosed = diagnose_google_login_state(url, html, text, has_totp=has_totp, phase="challenge")
    if diagnosed is not None:
        return diagnosed

    clean_url = _sanitize_url_for_display(url)
    hint = f"（当前页面: {clean_url}）" if clean_url else ""
    return LoginOutcome(
        success=False,
        reason=f"AccOps 未确认 Google 登录成功{hint}，可打开远程桌面 (noVNC) 查看页面状态",
        error_code="manual_verification_required",
        step="login",
        url=clean_url,
        needs_manual=True,
    )


def login_with_detail(
    page,
    email: str,
    password: str,
    totp_secret: str = "",
    recovery_email: str = "",
    *,
    on_step: Callable[[str, str, str], None] | None = None,
    cancel_token=None,
) -> LoginOutcome:
    """DrissionPage 同步登录 Google 账号，返回结构化诊断结果。

    支持断点续登：如果用户刚在远程桌面 (noVNC) 完成 reCAPTCHA 或部分验证，
    浏览器正停在目标账号的密码页 / 2FA 页 / 引导页，直接从当前页面继续完成登录，
    不再强行跳回 accounts.google.com/signin 冲掉已通过的人机验证。
    """
    def _emit(name: str, status: str, message: str = "") -> None:
        if on_step:
            try:
                on_step(name, status, message)
            except Exception:
                pass

    identity_candidates = _email_identity_candidates(email)
    has_totp = bool(totp_secret)

    if cancel_token:
        cancel_token.check()

    # 0. 先检查当前页面：若已登录或正处于目标账号的登录中途，直接续接
    cur_url, cur_html, cur_text = _page_text_snapshot(page)
    cur_url_lower = cur_url.casefold()
    cur_html_lower = cur_html.casefold()
    cur_text_lower = cur_text.casefold()
    cur_has_identity = any(
        candidate in cur_html_lower or candidate in cur_text_lower
        for candidate in identity_candidates
    )

    # 当前页若已经是 Google 的 /signin/rejected 废弃页，不得再导航到 myaccount
    # 或重新尝试登录；否则会冲掉现场并出现额外等待。
    diagnosed = _abandoned_login_outcome(
        cur_url,
        cur_html,
        cur_text,
        has_totp=has_totp,
        phase="login",
    )
    if diagnosed is not None:
        _emit("检查登录状态", "fail", diagnosed.reason)
        return diagnosed

    if _wait_for_login_success(page, email, timeout=0):
        logger.info("账号当前已在登录态, email=%s", email)
        _emit("检查登录状态", "ok", "账号已登录")
        return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(cur_url))

    # 浏览器可能停在上一次未处理完的人机验证页。开启 noCaptcha 时先自动打码；
    # 关闭、配置缺失或打码失败时仍沿用下方原有的人工接管返回逻辑。
    if _is_accounts_google_url(cur_url_lower) and (
        "challenge/recaptcha" in cur_url_lower or "challenge/captcha" in cur_url_lower
    ):
        diagnosed = diagnose_google_login_state(
            cur_url,
            cur_html,
            cur_text,
            has_totp=has_totp,
            phase="recaptcha",
        )
        if diagnosed is not None and diagnosed.error_code == "captcha_required":
            solved = solve_recaptcha_if_enabled(
                page,
                task_label="登录",
                on_step=_emit,
                cancel_token=cancel_token,
            )
            if solved:
                wait_page_stable(page, timeout=5)
                sleep_active_cancel(0.3, cancel_token)
            else:
                logger.warning("当前页面仍停在人机验证: %s", diagnosed.url)
            # 打码结束或失败后都重新看一次当前页；若 Google 已把页面导向
            # /signin/rejected，废弃号判定必须覆盖旧的 reCAPTCHA 结果。
            cur_url, cur_html, cur_text = _page_text_snapshot(page)
            cur_url_lower = cur_url.casefold()
            cur_html_lower = cur_html.casefold()
            cur_text_lower = cur_text.casefold()
            cur_has_identity = any(
                candidate in cur_html_lower or candidate in cur_text_lower
                for candidate in identity_candidates
            )
            # 不能用打码前的 diagnosed 继续判断。Google 可能在 token 回填后
            # 已进入密码页/2FA 页，也可能再次退回 reCAPTCHA；必须按刷新后的
            # 页面重新诊断，否则会把已经通过的验证误报成旧的 captcha_required。
            diagnosed = diagnose_google_login_state(
                cur_url,
                cur_html,
                cur_text,
                has_totp=has_totp,
                phase="recaptcha",
            )

        abandoned = _abandoned_login_outcome(
            cur_url,
            cur_html,
            cur_text,
            has_totp=has_totp,
            phase="recaptcha",
        )
        if abandoned is not None:
            _emit("检查登录状态", "fail", abandoned.reason)
            return abandoned
        if diagnosed is not None and diagnosed.error_code == "captcha_required":
            _emit("人机验证拦截", "fail", diagnosed.reason)
            return diagnosed

    resume_stage = ""
    login_entry_ready = False
    chooser_selected = False

    # Google 有已保存账号时会先进入 accounts.google.com/accountchooser。
    # 这不是登录后验证页；必须点击目标账号或“使用其他账号”，否则后续会一直空等。
    if _is_account_chooser_url(cur_url_lower):
        chooser_action = _select_or_switch_account_on_chooser(page, email)
        if chooser_action:
            _emit("选择登录账号", "ok", f"已处理账号选择页（{chooser_action}）")
            cur_url, cur_html, cur_text = _wait_for_account_chooser_transition(page)
            cur_url_lower = cur_url.casefold()
            cur_html_lower = cur_html.casefold()
            cur_text_lower = cur_text.casefold()
            chooser_selected = chooser_action == "selected"
            abandoned = _abandoned_login_outcome(
                cur_url,
                cur_html,
                cur_text,
                has_totp=has_totp,
                phase="account_chooser",
            )
            if abandoned is not None:
                _emit("选择登录账号", "fail", abandoned.reason)
                return abandoned
            if _wait_for_login_success(page, email, timeout=0):
                _emit("选择登录账号", "ok", "账号已自动登录")
                return LoginOutcome(
                    success=True,
                    reason=f"登录成功: {email}",
                    url=_sanitize_url_for_display(cur_url),
                )

        # 点击目标账号后仍留在选择页时，改为明确进入“使用其他账号”的邮箱流程。
        if _is_account_chooser_url(cur_url_lower):
            switch_action = _select_or_switch_account_on_chooser(
                page,
                email,
                switch_only=True,
            )
            if switch_action:
                _emit("选择登录账号", "info", "改为使用其他账号登录")
                chooser_selected = False
                cur_url, cur_html, cur_text = _wait_for_account_chooser_transition(page)
                cur_url_lower = cur_url.casefold()
                cur_html_lower = cur_html.casefold()
                cur_text_lower = cur_text.casefold()
                abandoned = _abandoned_login_outcome(
                    cur_url,
                    cur_html,
                    cur_text,
                    has_totp=has_totp,
                    phase="account_chooser",
                )
                if abandoned is not None:
                    _emit("选择登录账号", "fail", abandoned.reason)
                    return abandoned
                if _wait_for_login_success(page, email, timeout=0):
                    _emit("选择登录账号", "ok", "账号已自动登录")
                    return LoginOutcome(
                        success=True,
                        reason=f"登录成功: {email}",
                        url=_sanitize_url_for_display(cur_url),
                    )

        cur_has_identity = chooser_selected or any(
            candidate in cur_html_lower or candidate in cur_text_lower
            for candidate in identity_candidates
        )
        login_entry_ready = _is_google_identifier_url(cur_url_lower)

    cur_host, cur_path = _url_host_path(cur_url_lower)
    if _is_myaccount_interstitial_url(cur_url_lower) and cur_path != "/intro" and not cur_path.startswith("/intro/"):
        resume_stage = "challenge"
        _emit("续接当前登录流程", "ok", "检测到登录后引导/验证页，尝试自动跳过")
    elif _is_accounts_google_url(cur_url_lower) and "sessionexpired" not in cur_url_lower:
        if cur_has_identity and ("challenge/recaptcha" in cur_url_lower or "challenge/captcha" in cur_url_lower):
            diagnosed = diagnose_google_login_state(cur_url, cur_html, cur_text, has_totp=has_totp, phase="recaptcha")
            if diagnosed is not None:
                logger.warning("当前页面仍停在人机验证: %s", diagnosed.url)
                _emit("人机验证拦截", "fail", diagnosed.reason)
                return diagnosed
        if (cur_has_identity or chooser_selected) and _has_password_input(page):
            resume_stage = "password"
            _emit("续接当前登录流程", "ok", "检测到密码输入页，跳过邮箱步骤")
        elif (cur_has_identity or chooser_selected) and (
            "challenge/totp" in cur_url_lower
            or is_selection_challenge_url(cur_url_lower)
            or is_switchable_challenge_url(cur_url_lower)
        ):
            resume_stage = "challenge"
            _emit("续接当前登录流程", "ok", "检测到二次验证页，继续处理")
        elif "speedbump/" in cur_path:
            resume_stage = "challenge"
            _emit("续接当前登录流程", "ok", "检测到登录后引导页，尝试自动跳过")

    if not resume_stage and not login_entry_ready:
        # 1. 检测 user-data-dir 已有会话是否有效
        _emit("检查已有会话", "info", "myaccount.google.com")
        safe_navigate(page, with_google_hl("https://myaccount.google.com/"), min_wait=2.0)
        # myaccount 的账号身份可能晚于首个 DOM 快照渲染；短轮询可避免把
        # “加载中的已登录会话”误判成“其他账号”，进而多余地重走 /signin。
        url, html = _wait_for_myaccount_identity(
            page,
            email,
            cancel_token=cancel_token,
        )
        url_lower = url.casefold()
        html_lower = html.casefold()
        _, url_path = _url_host_path(url_lower)
        abandoned = _abandoned_login_outcome(
            url,
            html,
            has_totp=has_totp,
            phase="check_session",
        )
        if abandoned is not None:
            _emit("检查已有会话", "fail", abandoned.reason)
            return abandoned
        if _is_myaccount_authenticated_url(url_lower):
            if any(candidate in html_lower for candidate in identity_candidates):
                logger.info("账号已登录 (session 有效), email=%s", email)
                _emit("检查已有会话", "ok", "复用有效会话")
                return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(url))
            logger.info("浏览器已登录其他账号, 继续登录 %s", email)
        elif (
            (
                _is_myaccount_interstitial_url(url_lower)
                and url_path != "/intro"
                and not url_path.startswith("/intro/")
            )
            or "speedbump/" in url_path
        ):
            resume_stage = "challenge"
            _emit("检查已有会话", "info", "检测到登录后引导页，尝试自动跳过")

    if not resume_stage and not login_entry_ready:
        if cancel_token:
            cancel_token.check()
        _emit("打开 Google 登录页", "info", "accounts.google.com/signin")
        safe_navigate(page, with_google_hl("https://accounts.google.com/signin"), min_wait=1.5)

        if _wait_for_login_success(page, email, timeout=0):
            logger.info("账号已登录 (跳转到 myaccount), email=%s", email)
            _emit("打开 Google 登录页", "ok", "已自动跳转到账号主页")
            return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(safe_url(page)))

        # 已有登录 Cookie 时，/signin 仍可能跳到 accountchooser。
        # 复用同一个选择器，避免旧逻辑只识别英文按钮而卡住。
        signin_url, signin_html, signin_text = _page_text_snapshot(page)
        abandoned = _abandoned_login_outcome(
            signin_url,
            signin_html,
            signin_text,
            has_totp=has_totp,
            phase="signin",
        )
        if abandoned is not None:
            _emit("打开 Google 登录页", "fail", abandoned.reason)
            return abandoned
        if _is_account_chooser_url(signin_url):
            chooser_action = _select_or_switch_account_on_chooser(page, email)
            if chooser_action:
                _emit("选择登录账号", "ok", f"已处理账号选择页（{chooser_action}）")
                signin_url, signin_html, signin_text = _wait_for_account_chooser_transition(page)
                chooser_selected = chooser_action == "selected"
                abandoned = _abandoned_login_outcome(
                    signin_url,
                    signin_html,
                    signin_text,
                    has_totp=has_totp,
                    phase="account_chooser",
                )
                if abandoned is not None:
                    _emit("选择登录账号", "fail", abandoned.reason)
                    return abandoned
                if _wait_for_login_success(page, email, timeout=0):
                    _emit("选择登录账号", "ok", "账号已自动登录")
                    return LoginOutcome(
                        success=True,
                        reason=f"登录成功: {email}",
                        url=_sanitize_url_for_display(signin_url),
                    )

            if _is_account_chooser_url(signin_url):
                switch_action = _select_or_switch_account_on_chooser(
                    page,
                    email,
                    switch_only=True,
                )
                if switch_action:
                    _emit("选择登录账号", "info", "改为使用其他账号登录")
                    chooser_selected = False
                    signin_url, signin_html, signin_text = _wait_for_account_chooser_transition(page)
                    abandoned = _abandoned_login_outcome(
                        signin_url,
                        signin_html,
                        signin_text,
                        has_totp=has_totp,
                        phase="account_chooser",
                    )
                    if abandoned is not None:
                        _emit("选择登录账号", "fail", abandoned.reason)
                        return abandoned

            signin_url_lower = signin_url.casefold()
            signin_host, signin_path = _url_host_path(signin_url_lower)
            signin_identity = chooser_selected or any(
                candidate in signin_html.casefold()
                or candidate in signin_text.casefold()
                for candidate in identity_candidates
            )
            if (signin_identity or chooser_selected) and _has_password_input(page):
                resume_stage = "password"
                _emit("选择登录账号", "ok", "已进入密码输入页")
            elif (signin_identity or chooser_selected) and _is_accounts_google_url(signin_url_lower) and (
                "challenge/totp" in signin_path
                or is_selection_challenge_url(signin_url_lower)
                or is_switchable_challenge_url(signin_url_lower)
            ):
                resume_stage = "challenge"
                _emit("选择登录账号", "ok", "已进入二次验证页")
            elif "speedbump/" in signin_path:
                resume_stage = "challenge"
            elif _is_google_identifier_url(signin_url_lower):
                login_entry_ready = True

    if not resume_stage:
        # 2. 输入邮箱
        email_input = safe_ele(page, SEL_EMAIL_INPUT, timeout=10)
        if not email_input:
            use_another = (
                safe_ele(page, "text:Use another account", timeout=3)
                or safe_ele(page, "text:使用其他账号", timeout=1)
                or safe_ele(page, 'css:li [jsname="V1ur5d"][data-identifier=""]', timeout=1)
                or safe_ele(page, 'css:div[data-identifier=""]', timeout=1)
            )
            if use_another:
                safe_click(use_another, page=page)
                wait_page_stable(page, timeout=8)
                url, html, text = _page_text_snapshot(page)
                abandoned = _abandoned_login_outcome(
                    url,
                    html,
                    text,
                    has_totp=has_totp,
                    phase="email",
                )
                if abandoned is not None:
                    _emit("输入邮箱", "fail", abandoned.reason)
                    return abandoned
                email_input = safe_ele(page, SEL_EMAIL_INPUT, timeout=10)
        if not email_input:
            url, html, text = _page_text_snapshot(page)
            diagnosed = diagnose_google_login_state(url, html, text, has_totp=has_totp, phase="email")
            if diagnosed is not None:
                logger.error("找不到邮箱输入框 (%s): %s", diagnosed.error_code, diagnosed.url)
                _emit("输入邮箱", "fail", diagnosed.reason)
                return diagnosed
            clean_url = _sanitize_url_for_display(url)
            reason = f"找不到邮箱输入框（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 查看"
            logger.error("找不到邮箱输入框, URL: %s", clean_url)
            _emit("输入邮箱", "fail", reason)
            return LoginOutcome(
                success=False,
                reason=reason,
                error_code="manual_verification_required",
                step="email",
                url=clean_url,
                needs_manual=True,
            )

        _emit("输入邮箱", "info", email)
        safe_input(email_input, email, page=page)
        sleep_active_cancel(0.5, cancel_token)
        email_next = safe_ele(page, SEL_EMAIL_NEXT, timeout=5)
        if email_next:
            safe_click(email_next, page=page)
        else:
            logger.warning("找不到邮箱下一步按钮, URL: %s", _sanitize_url_for_display(safe_url(page)))
        wait_page_stable(page, timeout=10)
        _emit("输入邮箱", "ok", "已提交邮箱")

        # 3. 联合等待密码框或识别风控/人机验证拦截
        if cancel_token:
            cancel_token.check()
        wait_state, blocker = _wait_for_password_or_blocker(
            page,
            email,
            has_totp=has_totp,
            timeout=15.0,
            cancel_token=cancel_token,
            on_step=_emit,
        )
        if wait_state == "logged_in":
            _emit("等待密码页", "ok", "账号已登录")
            return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(safe_url(page)))
        if wait_state == "blocked" and blocker is not None:
            logger.error("邮箱提交后登录受阻 [%s]: %s (%s)", blocker.error_code, blocker.reason, blocker.url)
            _emit("等待密码页", "fail", blocker.reason)
            return blocker
        if wait_state == "timeout":
            url, html, text = _page_text_snapshot(page)
            clean_url = _sanitize_url_for_display(url)
            reason = f"提交邮箱后未出现密码输入框（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 查看"
            logger.error("找不到密码输入框, URL: %s", clean_url)
            _emit("等待密码页", "fail", reason)
            return LoginOutcome(
                success=False,
                reason=reason,
                error_code="manual_verification_required",
                step="password",
                url=clean_url,
                needs_manual=True,
            )

    # 4. 输入密码
    if resume_stage != "challenge":
        if cancel_token:
            cancel_token.check()
        _emit("输入密码", "info", "提交账号密码")
        if not enter_password(page, password, timeout=10):
            url, html, text = _page_text_snapshot(page)
            diagnosed = diagnose_google_login_state(url, html, text, has_totp=has_totp, phase="password")
            if diagnosed is not None:
                _emit("输入密码", "fail", diagnosed.reason)
                return diagnosed
            clean_url = _sanitize_url_for_display(url)
            reason = f"找不到密码输入框（当前页面: {clean_url or '未知'}），请打开远程桌面 (noVNC) 查看"
            logger.error("找不到密码输入框, URL: %s", clean_url)
            _emit("输入密码", "fail", reason)
            return LoginOutcome(
                success=False,
                reason=reason,
                error_code="manual_verification_required",
                step="password",
                url=clean_url,
                needs_manual=True,
            )
        _emit("输入密码", "ok", "已提交密码")

    # 5. 处理 TOTP、可跳过引导页与最终登录确认
    if cancel_token:
        cancel_token.check()
    _emit("完成验证与跳转", "info", "等待 Google 登录完成")
    outcome = _finish_login_with_diagnosis(
        page,
        email,
        totp_secret,
        on_step=_emit,
        cancel_token=cancel_token,
    )
    if outcome.success:
        _emit("完成验证与跳转", "ok", outcome.url or "已进入账号页")
    else:
        _emit("完成验证与跳转", "fail", outcome.reason)
    logger.info(
        "登录 %s: %s (%s), URL: %s",
        email,
        "OK" if outcome.success else "FAIL",
        outcome.error_code or "ok",
        outcome.url or _sanitize_url_for_display(safe_url(page)),
    )
    return outcome


def login_sync(page, email: str, password: str, totp_secret: str = "",
               recovery_email: str = "", cancel_token=None) -> bool:
    """DrissionPage 同步登录 Google 账号（向后兼容布尔返回值）。"""
    return login_with_detail(
        page,
        email,
        password,
        totp_secret,
        recovery_email,
        cancel_token=cancel_token,
    ).success


def handle_reauth_sync(page, password: str, totp_secret: str = "") -> str | None:
    """处理密码+TOTP 重验证, 返回 rapt token

    Returns: rapt token string, or None if no reauth needed
    """
    check_active_cancel()
    url = safe_url(page)
    if "challenge" not in url and "signin" not in url:
        # 检查 URL 中是否已有 rapt
        if "rapt=" in url:
            import re
            m = re.search(r'rapt=([^&]+)', url)
            return m.group(1) if m else None
        return None

    logger.info("密码重验证...")

    selection_expanded = False

    # 密码（若当前已在非密码二次验证页则跳过，避免空等 5s）
    url_lower = url.casefold()
    if selection_without_authenticator(page, url):
        raise GoogleAccountAbandonedError(ABANDONED_STOP_MESSAGE)
    if not (
        "challenge/totp" in url_lower
        or is_selection_challenge_url(url_lower)
        or is_switchable_challenge_url(url_lower)
    ):
        enter_password(page, password, timeout=5)

    # TOTP（支持非 2FA 二验自动点 Try another way → 选 Google Authenticator → 填 6 位码）
    if totp_secret:
        for _ in range(4):
            check_active_cancel()
            cur = safe_url(page)
            if "rapt=" in cur or "challenge" not in cur.casefold():
                break
            if selection_without_authenticator(page, cur, expanded=selection_expanded):
                raise GoogleAccountAbandonedError(ABANDONED_STOP_MESSAGE)
            action = switch_challenge_to_totp(page, totp_secret)
            if action == "totp_submitted":
                wait_page_stable(page, timeout=10)
                break
            if action in {"selected_authenticator", "clicked_try_another_way"}:
                selection_expanded = True
                wait_page_stable(page, timeout=8)
                continue
            break

    # 提取 rapt
    import re
    url = safe_url(page)
    m = re.search(r'rapt=([^&]+)', url)
    rapt = m.group(1) if m else None
    logger.info(f"rapt: {'获取成功' if rapt else '未获取到'}")
    if not rapt and selection_without_authenticator(
        page,
        safe_url(page),
        expanded=selection_expanded,
    ):
        raise GoogleAccountAbandonedError(ABANDONED_STOP_MESSAGE)
    return rapt


def get_rapt_sync(page, target_path: str, password: str, totp_secret: str = "") -> str | None:
    """导航到需要 rapt 的页面, 完成重验证, 返回 rapt token"""
    check_active_cancel()
    safe_navigate(page, with_google_hl(f"https://myaccount.google.com{target_path}"), min_wait=2.0)
    check_active_cancel()
    return handle_reauth_sync(page, password, totp_secret)
