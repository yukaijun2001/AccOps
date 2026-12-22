"""浏览器管理服务 - 使用 DrissionPage 实现登录与 rapt 获取

职责:
  1. 管理浏览器实例生命周期 (启动/停止)
  2. 登录 Google 账号 → 提取 cookies
  3. 导航到敏感页面 → 密码/TOTP 重验证 → 获取 rapt token
"""

import json
import logging
import os
import shutil
import signal
import subprocess
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from DrissionPage import ChromiumOptions, WebPage

from core.constants import (
    BROWSER_PORT_MAX,
    BROWSER_PORT_MIN,
    SEL_EMAIL_INPUT,
    SEL_EMAIL_NEXT,
    SEL_PASSWORD_INPUT,
)
from core.parsing import with_google_hl
from services.auth_steps import enter_password, enter_totp
from services.page_wait import (
    safe_click,
    safe_ele,
    safe_input,
    safe_navigate,
    safe_url,
    wait_page_stable,
)

logger = logging.getLogger(__name__)

# 浏览器用户数据根目录
PROFILES_DIR = Path(__file__).resolve().parent.parent / ".browser_profiles"

_DOCKER_WEBGL_ARGS = (
    "--use-gl=angle",
    "--use-angle=swiftshader",
    "--enable-unsafe-swiftshader",
    "--enable-webgl",
    "--ignore-gpu-blocklist",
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
    co.set_argument("--lang", language)
    co.set_argument("--accept-lang", language)
    co.set_argument("--disable-blink-features=AutomationControlled")
    co.set_argument(f"--window-size={win_width},{win_height}")
    co.set_argument("--window-position=0,0")

    if user_agent:
        co.set_argument(f"--user-agent={user_agent}")

    if webrtc_disabled:
        co.set_argument("--webrtc-ip-handling-policy=disable_non_proxied_udp")
        co.set_argument("--force-webrtc-ip-handling-policy")

    # Docker's default seccomp profile blocks Chromium's user/PID namespace
    # setup even when chromium-sandbox is installed.  Keep the fallback
    # container-only: local development still uses Chromium's normal sandbox.
    if is_docker:
        co.set_argument("--no-sandbox")
        # 无 GPU 容器默认 WebGL 为 null，容易触发 Google BotGuard / reCAPTCHA；
        # 显式启用 SwiftShader 软渲染补齐 WebGL/WebGL2 上下文。
        for arg in _DOCKER_WEBGL_ARGS:
            co.set_argument(arg)

    if headless:
        co.headless()

    # 代理
    if profile is not None and getattr(profile, "proxy_type", "") and getattr(profile, "proxy_host", ""):
        proxy_url = f"{profile.proxy_type}://{profile.proxy_host}:{profile.proxy_port}"
        co.set_argument(f"--proxy-server={proxy_url}")

    return co


def _page_text_snapshot(page) -> tuple[str, str, str]:
    """安全读取当前页面 (url, html, inner_text)。"""
    try:
        url = safe_url(page)
    except Exception:
        url = ""
    try:
        html = page.html or ""
    except Exception:
        html = ""
    text = ""
    try:
        text = str(page.run_js("return document.body ? document.body.innerText : ''") or "")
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

    # 1. reCAPTCHA / 人机验证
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

    # 3. 密码错误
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

    # 6. 手机短信/语音验证
    if (
        "challenge/iap" in url_lower
        or "challenge/ipp" in url_lower
        or "challenge/sms" in url_lower
        or "confirm your phone number" in haystack
        or "get a verification code" in haystack
        or "获取验证码" in haystack
    ):
        return LoginOutcome(
            success=False,
            reason="Google 要求手机/短信验证，请打开远程桌面 (noVNC) 手动完成验证后点击“继续登录”",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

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

    # 8. 2FA / TOTP 验证页
    if "challenge/totp" in url_lower or "challenge/ootp" in url_lower:
        if "wrong code" in haystack or "验证码有误" in haystack or "代码不正确" in haystack:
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

    # 9. 其他需要人工选择或确认的 challenge 页（如备用邮箱/安全密钥/选择页）
    if any(marker in url_lower for marker in (
        "challenge/selection",
        "challenge/kpe",
        "challenge/kpp",
        "challenge/sk",
        "challenge/bc",
        "challenge/ipe",
    )):
        return LoginOutcome(
            success=False,
            reason="Google 需要额外的二次验证（如备用邮箱/验证方式选择），请打开远程桌面 (noVNC) 手动完成验证",
            error_code="manual_verification_required",
            step="challenge",
            url=clean_url,
            needs_manual=True,
        )

    return None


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
        try:
            url = safe_url(page)
        except Exception:
            url = ""
        try:
            html = (page.html or "").casefold()
        except Exception:
            html = ""
        return url.casefold(), html

    def _is_success(url: str, html: str) -> bool:
        # 页面明确带目标账号身份时，myaccount 主页/子页均可视为成功。
        has_identity = any(candidate in html for candidate in identity_candidates)
        is_account_page = (
            "myaccount.google.com" in url
            and "account/about" not in url
            and "signin" not in url
            and "sessionexpired" not in url
        )
        if is_account_page and (has_identity or not raw_target):
            return True

        # 登录完成后的 Google 页面有时不是 myaccount（例如首页/服务页），
        # 但页面 HTML 会包含目标账号身份。排除登录和验证中的 URL。
        return (
            "google.com" in url
            and has_identity
            and not any(marker in url for marker in
                        ("/signin", "challenge", "sessionexpired",
                         "rotatecookiespage"))
        )

    while True:
        url, html = _snapshot()
        if _is_success(url, html):
            return True
        if time.monotonic() >= deadline:
            break
        time.sleep(min(max(0.05, poll_interval), max(0.0, deadline - time.monotonic())))

    # 最后的可见账号菜单检查，兼容页面 HTML 暂未包含邮箱但已完成登录的情况。
    try:
        avatar = (
            safe_ele(page, "@aria-label=Google Account", timeout=2)
            or safe_ele(page, "img.gb_q", timeout=1)
            or safe_ele(page, 'css:a[href*="SignOutOptions"]', timeout=1)
        )
    except Exception:
        avatar = None
    return bool(avatar)


_LOGIN_SKIP_LABELS = (
    "以后再说",
    "稍后再说",
    "暂不设置",
    "现在不设置",
    "Not now",
    "Maybe later",
    "Remind me later",
    "Skip",
)


def _click_login_skip(page) -> str:
    """点击登录后的可跳过提示，返回命中的按钮文字。

    单独用元素定位容易受页面刚刷新、按钮由 c-wiz 延迟挂载影响；这里用实时
    DOM 扫描并按可见性过滤。Passkey 引导页使用 "以后再说" / "Not now"。
    """
    labels = json.dumps(_LOGIN_SKIP_LABELS, ensure_ascii=False)
    js = r"""
    return (function(labels) {
      var wanted = labels.map(function(value) {
        return String(value).trim().toLowerCase();
      });
      var nodes = document.querySelectorAll(
        'button, a, [role="button"], [jsname][role="link"]'
      );
      for (var i = 0; i < nodes.length; i++) {
        var node = nodes[i];
        if (!node.getClientRects().length) continue;
        if (node.getAttribute('aria-disabled') === 'true' || node.disabled) continue;
        var text = (node.textContent || '').replace(/\s+/g, ' ').trim();
        if (wanted.indexOf(text.toLowerCase()) !== -1) {
          node.click();
          return text;
        }
      }
      return '';
    })(__ACC_LOGIN_SKIP_LABELS__)
    """.replace("__ACC_LOGIN_SKIP_LABELS__", labels)

    surfaces = [page]
    try:
        surfaces.extend(page.get_frames() or [])
    except Exception:
        pass
    for surface in surfaces:
        try:
            clicked = str(surface.run_js(js) or "").strip()
            if clicked:
                return clicked
        except Exception:
            continue
    return ""


def _finish_login_challenges(
    page,
    email: str,
    totp_secret: str = "",
    *,
    timeout: float = 25.0,
    cancel_token=None,
) -> bool:
    """轮询登录后的 TOTP 与可跳过引导页，直到登录成功或超时。

    Google 在密码提交后可能异步跳到 Passkey 引导页；用户要求全部可跳过项
    直接点“以后再说”/“Not now”。同时兼容 TOTP 页面延迟出现。
    """
    deadline = time.monotonic() + timeout
    last_totp_at = 0.0
    last_totp_url = ""

    while time.monotonic() < deadline:
        if cancel_token:
            cancel_token.check()
        if _wait_for_login_success(page, email, timeout=0):
            return True

        url = safe_url(page)
        if (
            totp_secret
            and "challenge" in url.casefold()
            and (url != last_totp_url or time.monotonic() - last_totp_at >= 12)
        ):
            totp_input = safe_ele(
                page,
                'css:input[autocomplete="one-time-code"], input[type="tel"]',
                timeout=0.2,
                retries=1,
            )
            if totp_input and enter_totp(page, totp_secret, timeout=3):
                last_totp_at = time.monotonic()
                last_totp_url = url
                logger.info("登录 TOTP 已提交: %s", url)
                wait_page_stable(page, timeout=10)
                continue

        skipped = _click_login_skip(page)
        if skipped:
            logger.info("跳过登录中间页按钮: %s (%s)", skipped, url)
            time.sleep(0.8)
            wait_page_stable(page, timeout=8)
            continue

        time.sleep(0.5)
    return _wait_for_login_success(page, email, timeout=0)


@dataclass
class BrowserInstance:
    """运行中的浏览器实例"""
    profile_id: int
    page: object = field(default=None, repr=False)
    data_dir: str = ""
    cookies: dict = field(default_factory=dict)


class BrowserManager:
    """管理所有 DrissionPage 浏览器实例"""

    def __init__(self):
        self._instances: dict[int, BrowserInstance] = {}
        PROFILES_DIR.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def _get_data_dir(profile_id: int, account_email: str = "") -> Path:
        """获取 profile 对应的 user-data-dir"""
        mapping_file = PROFILES_DIR / ".mapping.json"
        mapping = {}
        if mapping_file.exists():
            try:
                mapping = json.loads(mapping_file.read_text())
            except Exception:
                mapping = {}

        key = str(profile_id)
        need_new = key not in mapping

        # 已有 mapping 但账号不匹配时，说明 profile 被重新关联了，需要新建目录
        if not need_new and account_email:
            email_prefix = account_email.split("@")[0].lower()
            existing_dir = mapping[key].lower()
            if email_prefix not in existing_dir:
                logger.info(f"[browser] profile {profile_id} 账号已变更, 重新分配目录 ({mapping[key]} -> {account_email})")
                need_new = True

        if need_new:
            prefix = account_email.split("@")[0] if account_email else f"profile{profile_id}"
            prefix = "".join(c if c.isalnum() or c in "._-" else "_" for c in prefix)
            short_id = uuid.uuid4().hex[:8]
            mapping[key] = f"{prefix}_{short_id}"
            mapping_file.write_text(json.dumps(mapping, indent=2))

        data_dir = PROFILES_DIR / mapping[key]
        data_dir.mkdir(parents=True, exist_ok=True)
        return data_dir

    @staticmethod
    def _process_alive(pid: int | None) -> bool:
        """检测 PID 对应的进程是否存活 (POSIX: signal 0 探测)

        已知边界: 仅校验 PID 当前对应一个活进程, 无法区分是否为原浏览器进程。
        极端场景 (浏览器死亡 + OS 将相同 PID 复用给其他进程) 下会误判为存活。
        实际触发概率极低, 当前实现接受该边界条件。后续如需更严格校验,
        可引入 psutil.Process(pid).create_time() 比对启动时刻。
        """
        if not pid or pid <= 0:
            return False
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            # 进程存在但无权发送信号, 视为存活
            return True
        except OSError:
            return False

    @staticmethod
    def _instance_pid(instance: BrowserInstance | None) -> int | None:
        """安全提取 instance 对应的浏览器进程 PID, 不可访问返回 None"""
        if not instance or not instance.page:
            return None
        try:
            return instance.page.process_id
        except Exception:
            return None

    @classmethod
    def _check_alive(cls, instance: BrowserInstance | None) -> bool:
        """探活某个 instance 对应的浏览器进程"""
        return cls._process_alive(cls._instance_pid(instance))

    @staticmethod
    def _terminate_pid(pid: int | None) -> bool:
        """向 PID 发送 SIGTERM 强制退出, 成功返回 True"""
        if not pid or pid <= 0:
            return False
        try:
            os.kill(pid, signal.SIGTERM)
            return True
        except (ProcessLookupError, PermissionError, OSError):
            return False

    def prune_dead_instances(self) -> list[int]:
        """剔除所有进程已退出的僵尸 instance, 返回被清理的 profile_id 列表

        典型触发场景: 用户在桌面手动关闭浏览器窗口 / Cmd+Q 强制退出后,
        后端 `_instances` 字典里仍残留记录, 导致 is_running 误报。

        注意: 进程已死后不再调用 page.quit() —— DrissionPage 内部会通过 CDP
        socket 通信, 进程不在了会卡到 socket 超时。直接丢弃 instance 引用,
        让 GC 回收即可。
        """
        dead: list[int] = [
            profile_id
            for profile_id in list(self._instances.keys())
            if not self._check_alive(self._instances.get(profile_id))
        ]

        for profile_id in dead:
            self._instances.pop(profile_id, None)
            logger.info(f"[browser] 清理僵尸 instance: profile_id={profile_id}")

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

        for profile_id in list(self._instances.keys()):
            instance = self._instances.pop(profile_id, None)
            pid = self._instance_pid(instance)

            if self._process_alive(pid):
                cleared_alive.append(profile_id)
                if pid is not None and self._terminate_pid(pid):
                    killed_pids.append(pid)
            else:
                cleared_dead.append(profile_id)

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
        instance = self._instances.get(profile_id)
        if instance is None:
            return False
        if self._check_alive(instance):
            return True
        # 僵尸 instance 自动清理
        self._instances.pop(profile_id, None)
        logger.info(f"[browser] is_running 探测到僵尸 instance, 已清理: profile_id={profile_id}")
        return False

    def get_running_ids(self) -> list[int]:
        self.prune_dead_instances()
        return list(self._instances.keys())

    def find_profile_id_by_page(self, page) -> int | None:
        """根据 DrissionPage 实例反查 profile_id, 找不到返回 None。"""
        for pid, inst in self._instances.items():
            if inst.page is page:
                return pid
        return None

    @staticmethod
    def _is_headless_mode() -> bool:
        from services.runtime_config import get_bool
        return get_bool("headless_mode")

    async def launch(self, profile, *, headless: bool | None = None) -> BrowserInstance:
        """启动 DrissionPage 浏览器实例

        Args:
            profile: BrowserProfile ORM 对象或 profile_id
            headless: 强制指定无头模式, None 则读取数据库设置
        """
        from models.orm import BrowserProfile
        profile_id = profile.id if isinstance(profile, BrowserProfile) else profile
        account_email = ""
        if hasattr(profile, "account") and profile.account:
            account_email = profile.account.email

        if self.is_running(profile_id):
            raise RuntimeError(f"Profile {profile_id} 已在运行中")

        data_dir = self._get_data_dir(profile_id, account_email)
        use_headless = headless if headless is not None else self._is_headless_mode()

        # 每个实例使用独立随机端口，避免接管已有浏览器
        import random
        port = random.randint(BROWSER_PORT_MIN, BROWSER_PORT_MAX)
        co = build_chromium_options(
            port,
            data_dir,
            profile,
            headless=use_headless,
        )

        page = WebPage(chromium_options=co)

        # 若配置了自定义时区，通过 CDP 覆盖浏览器时区，避免与代理地区或 UTC 冲突。
        timezone = (getattr(profile, "timezone", "") or "").strip()
        if timezone:
            try:
                page.run_cdp("Emulation.setTimezoneOverride", timezoneId=timezone)
            except Exception as exc:
                logger.debug("设置浏览器时区覆盖失败 (%s): %s", timezone, exc)

        instance = BrowserInstance(
            profile_id=profile_id,
            page=page,
            data_dir=str(data_dir),
        )
        self._instances[profile_id] = instance
        logger.info(f"Browser launched: profile_id={profile_id}")
        return instance

    def focus_window(self, profile_id: int) -> bool:
        """将指定 profile 的浏览器窗口置顶聚焦，便于在 noVNC 远程桌面中操作。"""
        if not self.is_running(profile_id):
            return False
        instance = self._instances.get(profile_id)
        if not instance or not instance.page:
            return False

        focused = False
        try:
            instance.page.run_cdp("Page.bringToFront")
            focused = True
        except Exception as exc:
            logger.debug("CDP Page.bringToFront 失败 (profile_id=%s): %s", profile_id, exc)

        pid = self._instance_pid(instance)
        if pid and shutil.which("xdotool"):
            try:
                res = subprocess.run(
                    ["xdotool", "search", "--pid", str(pid)],
                    capture_output=True,
                    text=True,
                    timeout=3,
                    check=False,
                )
                window_ids = [line.strip() for line in res.stdout.splitlines() if line.strip()]
                if window_ids:
                    subprocess.run(
                        ["xdotool", "windowactivate", "--sync", window_ids[-1]],
                        capture_output=True,
                        text=True,
                        timeout=3,
                        check=False,
                    )
                    focused = True
            except Exception as exc:
                logger.debug("xdotool 激活窗口失败 (profile_id=%s, pid=%s): %s", profile_id, pid, exc)

        return focused

    async def stop(self, profile_id: int) -> None:
        """停止浏览器实例"""
        instance = self._instances.pop(profile_id, None)
        if not instance:
            raise RuntimeError(f"Profile {profile_id} 未在运行")

        try:
            if instance.page:
                instance.page.quit()
        except Exception as e:
            logger.warning(f"Error closing browser: {e}")

        logger.info(f"Browser stopped: profile_id={profile_id}")

    async def stop_all(self) -> None:
        for profile_id in list(self._instances.keys()):
            try:
                await self.stop(profile_id)
            except Exception as e:
                logger.warning(f"Error stopping profile {profile_id}: {e}")

    def get_status(self, profile_id: int) -> dict:
        """查询浏览器运行状态

        副作用: 走 is_running 探活, 命中僵尸 instance 时会顺带清理记录。
        从用户视角无害 (清理本应清理的脏数据), 但严格 REST 风格下 GET 应幂等。
        """
        if not self.is_running(profile_id):
            return {"status": "stopped", "profile_id": profile_id}
        return {"status": "running", "profile_id": profile_id}

    def get_instance(self, profile_id: int) -> BrowserInstance | None:
        return self._instances.get(profile_id)

    def get_page(self, profile_id: int):
        instance = self._instances.get(profile_id)
        return instance.page if instance else None

    def get_cookies(self, profile_id: int) -> dict[str, str]:
        """从浏览器实例提取 Google 域的 cookies

        优先使用 myaccount.google.com 域的 cookie 值 (FamilyAPI 需要),
        其次 accounts.google.com, 再次 .google.com。
        同名 cookie 高优先级域覆盖低优先级域。
        """
        instance = self._instances.get(profile_id)
        if not instance or not instance.page:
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
        for c in instance.page.cookies(all_domains=True):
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

        mapping_file = PROFILES_DIR / ".mapping.json"
        mapping = {}
        if mapping_file.exists():
            try:
                mapping = json.loads(mapping_file.read_text())
            except Exception:
                mapping = {}

        key = str(profile_id)
        dir_name = mapping.get(key)
        if dir_name:
            data_dir = PROFILES_DIR / dir_name
            if data_dir.exists():
                shutil.rmtree(data_dir)
                logger.info(f"Profile data deleted: {data_dir}")
            del mapping[key]
            mapping_file.write_text(json.dumps(mapping, indent=2))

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

    def get_storage_stats(self) -> dict:
        """获取浏览器 profile 存储统计"""
        if not PROFILES_DIR.exists():
            return {"total_bytes": 0, "profile_count": 0, "cleanable_bytes": 0, "profiles": []}

        mapping_file = PROFILES_DIR / ".mapping.json"
        mapping: dict = {}
        if mapping_file.exists():
            try:
                mapping = json.loads(mapping_file.read_text())
            except Exception:
                pass

        # 反转 mapping: dir_name -> profile_id
        dir_to_pid = {v: k for k, v in mapping.items()}

        total_bytes = 0
        cleanable_bytes = 0
        profiles_info: list[dict] = []

        for child in sorted(PROFILES_DIR.iterdir()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            size = self._dir_size_bytes(child)
            total_bytes += size

            # 计算可清理缓存大小（目录 + 文件）
            cache_size = sum(self._dir_size_bytes(d) for d in self._iter_cleanable_dirs(child))
            cache_size += sum(f.stat().st_size for f in self._iter_cleanable_files(child))
            cleanable_bytes += cache_size

            pid = dir_to_pid.get(child.name)
            profiles_info.append({
                "dir_name": child.name,
                "profile_id": int(pid) if pid else None,
                "total_bytes": size,
                "cache_bytes": cache_size,
            })

        # 按大小降序
        profiles_info.sort(key=lambda p: p["total_bytes"], reverse=True)

        return {
            "total_bytes": total_bytes,
            "profile_count": len(profiles_info),
            "cleanable_bytes": cleanable_bytes,
            "profiles": profiles_info,
        }

    def clean_all_caches(self) -> dict:
        """清理所有 profile 的 Chromium 缓存子目录（保留 cookies/登录态）"""
        # 先剔除僵尸 instance, 避免桌面手动关闭的浏览器仍占着 "运行中" 名额
        pruned_dead = self.prune_dead_instances()
        running_ids = set(self._instances.keys())
        mapping_file = PROFILES_DIR / ".mapping.json"
        mapping: dict = {}
        if mapping_file.exists():
            try:
                mapping = json.loads(mapping_file.read_text())
            except Exception:
                pass

        # 运行中的 profile 对应的目录名
        running_dirs: set = set()
        for pid in running_ids:
            dir_name = mapping.get(str(pid))
            if dir_name:
                running_dirs.add(dir_name)

        freed_bytes = 0
        cleaned_count = 0
        skipped_running = 0

        for child in PROFILES_DIR.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue

            if child.name in running_dirs:
                skipped_running += 1
                continue

            for subdir in self._iter_cleanable_dirs(child):
                size = self._dir_size_bytes(subdir)
                try:
                    shutil.rmtree(subdir)
                    freed_bytes += size
                except OSError as e:
                    logger.warning(f"清理 {subdir} 失败: {e}")

            for f in self._iter_cleanable_files(child):
                try:
                    size = f.stat().st_size
                    f.unlink()
                    freed_bytes += size
                except OSError as e:
                    logger.warning(f"清理 {f} 失败: {e}")

            cleaned_count += 1

        logger.info(f"缓存清理完成: 清理 {cleaned_count} 个 profile, 释放 {freed_bytes / 1024 / 1024:.1f} MB")

        return {
            "cleaned_count": cleaned_count,
            "freed_bytes": freed_bytes,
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
) -> tuple[str, LoginOutcome | None]:
    """邮箱提交后联合等待密码框出现，同时实时识别 reCAPTCHA/报错以便快速失败。

    Returns:
        ("password", None) | ("logged_in", None) | ("blocked", LoginOutcome) | ("timeout", None)
    """
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if cancel_token:
            cancel_token.check()
        if _wait_for_login_success(page, email, timeout=0):
            return "logged_in", None
        if _has_password_input(page):
            return "password", None

        url, html, text = _page_text_snapshot(page)
        diagnosed = diagnose_google_login_state(
            url,
            html,
            text,
            has_totp=has_totp,
            phase="password",
        )
        if diagnosed is not None:
            return "blocked", diagnosed

        if time.monotonic() >= deadline:
            return "timeout", None
        time.sleep(min(0.4, max(0.0, deadline - time.monotonic())))


def _finish_login_with_diagnosis(
    page,
    email: str,
    totp_secret: str = "",
    *,
    timeout: float = 25.0,
    cancel_token=None,
) -> LoginOutcome:
    """处理密码提交后的 TOTP / Passkey 跳过 / 重定向，并在阻塞时返回明确原因。"""
    deadline = time.monotonic() + timeout
    last_totp_at = 0.0
    last_totp_url = ""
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

        # 优先尝试提交 TOTP（包含 challenge/selection 选择 Authenticator）
        if (
            has_totp
            and "challenge" in url_lower
            and (url != last_totp_url or time.monotonic() - last_totp_at >= 12)
        ):
            totp_input = safe_ele(
                page,
                'css:input[autocomplete="one-time-code"], input[type="tel"]',
                timeout=0.2,
                retries=1,
            )
            can_select_auth = "challenge/selection" in url_lower and any(
                kw in (text or html).casefold()
                for kw in ("authenticator", "验证器")
            )
            if (totp_input or can_select_auth) and enter_totp(page, totp_secret, timeout=3):
                last_totp_at = time.monotonic()
                last_totp_url = url
                manual_blocker_since = None
                manual_blocker = None
                logger.info("登录 TOTP 已提交: %s", _sanitize_url_for_display(url))
                wait_page_stable(page, timeout=10)
                continue

        skipped = _click_login_skip(page)
        if skipped:
            manual_blocker_since = None
            manual_blocker = None
            logger.info("跳过登录中间页按钮: %s (%s)", skipped, _sanitize_url_for_display(url))
            time.sleep(0.8)
            wait_page_stable(page, timeout=8)
            continue

        diagnosed = diagnose_google_login_state(
            url,
            html,
            text,
            has_totp=has_totp,
            phase="challenge",
        )
        if diagnosed is not None:
            # 密码错误、账号停用、reCAPTCHA、明确拒绝可立即返回；其他 challenge 给 2.5s 缓冲避开瞬时跳转
            if diagnosed.error_code in {"invalid_credentials", "captcha_required", "login_rejected"}:
                return diagnosed
            now = time.monotonic()
            if manual_blocker_since is None or (manual_blocker and manual_blocker.error_code != diagnosed.error_code):
                manual_blocker_since = now
                manual_blocker = diagnosed
            elif now - manual_blocker_since >= 2.5:
                return diagnosed
        else:
            manual_blocker_since = None
            manual_blocker = None

        time.sleep(0.5)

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
    cur_has_identity = any(candidate in cur_html_lower for candidate in identity_candidates)

    if _wait_for_login_success(page, email, timeout=0):
        logger.info("账号当前已在登录态, email=%s", email)
        _emit("检查登录状态", "ok", "账号已登录")
        return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(cur_url))

    resume_stage = ""
    if "accounts.google.com" in cur_url_lower and "sessionexpired" not in cur_url_lower:
        if cur_has_identity and ("challenge/recaptcha" in cur_url_lower or "challenge/captcha" in cur_url_lower):
            diagnosed = diagnose_google_login_state(cur_url, cur_html, cur_text, has_totp=has_totp, phase="recaptcha")
            if diagnosed is not None:
                logger.warning("当前页面仍停在人机验证: %s", diagnosed.url)
                _emit("人机验证拦截", "fail", diagnosed.reason)
                return diagnosed
        if cur_has_identity and _has_password_input(page):
            resume_stage = "password"
            _emit("续接当前登录流程", "ok", "检测到密码输入页，跳过邮箱步骤")
        elif cur_has_identity and any(
            marker in cur_url_lower for marker in ("challenge/totp", "challenge/ootp", "challenge/selection")
        ):
            resume_stage = "challenge"
            _emit("续接当前登录流程", "ok", "检测到二次验证页，继续处理")
        elif "speedbump/" in cur_url_lower:
            resume_stage = "challenge"
            _emit("续接当前登录流程", "ok", "检测到登录后引导页，尝试自动跳过")

    if not resume_stage:
        # 1. 检测 user-data-dir 已有会话是否有效
        _emit("检查已有会话", "info", "myaccount.google.com")
        safe_navigate(page, with_google_hl("https://myaccount.google.com/"), min_wait=2.0)
        url, html, _ = _page_text_snapshot(page)
        url_lower = url.casefold()
        html_lower = html.casefold()
        if "myaccount.google.com" in url_lower and "account/about" not in url_lower and "signin" not in url_lower:
            if any(candidate in html_lower for candidate in identity_candidates):
                logger.info("账号已登录 (session 有效), email=%s", email)
                _emit("检查已有会话", "ok", "复用有效会话")
                return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(url))
            logger.info("浏览器已登录其他账号, 继续登录 %s", email)

        if cancel_token:
            cancel_token.check()
        _emit("打开 Google 登录页", "info", "accounts.google.com/signin")
        safe_navigate(page, with_google_hl("https://accounts.google.com/signin"), min_wait=1.5)

        if _wait_for_login_success(page, email, timeout=0):
            logger.info("账号已登录 (跳转到 myaccount), email=%s", email)
            _emit("打开 Google 登录页", "ok", "已自动跳转到账号主页")
            return LoginOutcome(success=True, reason=f"登录成功: {email}", url=_sanitize_url_for_display(safe_url(page)))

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
        time.sleep(0.5)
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
    url = safe_url(page)
    if "challenge" not in url and "signin" not in url:
        # 检查 URL 中是否已有 rapt
        if "rapt=" in url:
            import re
            m = re.search(r'rapt=([^&]+)', url)
            return m.group(1) if m else None
        return None

    logger.info("密码重验证...")

    # 密码
    enter_password(page, password, timeout=5)

    # TOTP
    if "challenge" in safe_url(page) and totp_secret:
        enter_totp(page, totp_secret, timeout=5)

    # 提取 rapt
    import re
    url = safe_url(page)
    m = re.search(r'rapt=([^&]+)', url)
    rapt = m.group(1) if m else None
    logger.info(f"rapt: {'获取成功' if rapt else '未获取到'}")
    return rapt


def get_rapt_sync(page, target_path: str, password: str, totp_secret: str = "") -> str | None:
    """导航到需要 rapt 的页面, 完成重验证, 返回 rapt token"""
    safe_navigate(page, with_google_hl(f"https://myaccount.google.com{target_path}"), min_wait=2.0)
    return handle_reauth_sync(page, password, totp_secret)
