"""登录原因诊断、断点续登与容器指纹参数单元测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from services import browser
from services.automation.core.login import auto_login_sync
from services.automation.types import ErrorCode


@pytest.mark.parametrize(
    ("url", "html", "text", "has_totp", "expected_code", "expected_manual"),
    [
        (
            "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=secret123&dsh=abc",
            "<iframe>google.com/recaptcha/enterprise/anchor</iframe>",
            "Verify it's you Confirm you’re not a robot Next",
            True,
            "captcha_required",
            True,
        ),
        (
            "https://accounts.google.com/v3/signin/identifier",
            "",
            "Couldn't find your Google Account",
            False,
            "invalid_credentials",
            False,
        ),
        (
            "https://accounts.google.com/v3/signin/challenge/pwd",
            "",
            "Wrong password. Try again or click Forgot password to reset it.",
            True,
            "invalid_credentials",
            False,
        ),
        (
            "https://accounts.google.com/v3/signin/deniedsigninrejected?TL=secret",
            "",
            "Couldn't sign you in This browser or app may not be secure",
            True,
            "login_rejected",
            True,
        ),
        (
            "https://accounts.google.com/v3/signin/challenge/iap?TL=secret",
            "",
            "Confirm your phone number to get a verification code",
            True,
            "manual_verification_required",
            True,
        ),
        (
            "https://accounts.google.com/v3/signin/challenge/dp?TL=secret",
            "",
            "Check your phone",
            True,
            "manual_verification_required",
            True,
        ),
        (
            "https://accounts.google.com/v3/signin/challenge/totp?TL=secret",
            "",
            "Enter the 6-digit code",
            False,
            "invalid_credentials",
            True,
        ),
    ],
)
def test_diagnose_google_login_state(
    url,
    html,
    text,
    has_totp,
    expected_code,
    expected_manual,
):
    outcome = browser.diagnose_google_login_state(
        url,
        html,
        text,
        has_totp=has_totp,
    )
    assert outcome is not None
    assert outcome.success is False
    assert outcome.error_code == expected_code
    assert outcome.needs_manual is expected_manual
    assert "TL=" not in outcome.url
    assert "dsh=" not in outcome.url


class _FakeLoginPage:
    def __init__(self, url: str, html: str, text: str = ""):
        self.url = url
        self.html = html
        self.text = text
        self.navigated: list[str] = []

    def run_js(self, script: str):
        if "innerText" in script:
            return self.text
        if "document.readyState" in script:
            return "complete"
        return ""

    def ele(self, selector: str, timeout: float = 0):
        return None

    def get_frames(self):
        return []


def test_auto_login_exposes_recaptcha_reason_and_error_code(monkeypatch):
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=sensitive",
        html="<div>owner.user517@gmail.com</div><iframe src='https://www.google.com/recaptcha/enterprise/anchor'></iframe>",
        text="Verify it's you Confirm you’re not a robot",
    )
    monkeypatch.setattr(browser, "safe_navigate", lambda p, target, **kw: p.navigated.append(target))

    result = auto_login_sync(page, "Owner.User517@gmail.com", "pwd")

    assert result.success is False
    assert result.error_code == ErrorCode.CAPTCHA_REQUIRED
    assert "reCAPTCHA" in result.message
    assert result.extra["needs_manual"] is True
    assert result.extra["current_url"] == "https://accounts.google.com/v3/signin/challenge/recaptcha"
    # 当前页面已在目标账号的 recaptcha，不应强行重新导航冲掉页面
    assert page.navigated == []


def test_login_resumes_from_password_page_after_manual_recaptcha(monkeypatch):
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/pwd?TL=abc",
        html="<div>owneruser517@gmail.com</div><input type='password'>",
        text="Welcome owneruser517@gmail.com Enter your password",
    )
    password_called = []

    monkeypatch.setattr(browser, "safe_navigate", lambda p, target, **kw: p.navigated.append(target))
    monkeypatch.setattr(browser, "_has_password_input", lambda p: "challenge/pwd" in p.url)

    def _fake_enter_password(p, pwd, timeout=10):
        password_called.append(pwd)
        p.url = "https://myaccount.google.com/"
        p.html = "<meta content='owneruser517@gmail.com'>"
        p.text = "Welcome"
        return True

    monkeypatch.setattr(browser, "enter_password", _fake_enter_password)

    outcome = browser.login_with_detail(page, "Owner.User517@gmail.com", "secret-pass")

    assert outcome.success is True
    assert password_called == ["secret-pass"]
    assert page.navigated == []


def test_login_reuses_dotted_gmail_session_on_myaccount(monkeypatch):
    page = _FakeLoginPage(url="about:blank", html="", text="")

    def _fake_navigate(p, target, **kw):
        p.navigated.append(target)
        if "myaccount.google.com" in target:
            p.url = "https://myaccount.google.com/"
            p.html = "<meta content='owneruser517@gmail.com'>"

    monkeypatch.setattr(browser, "safe_navigate", _fake_navigate)

    outcome = browser.login_with_detail(page, "Owner.User517@gmail.com", "secret-pass")

    assert outcome.success is True
    assert page.navigated == ["https://myaccount.google.com/?hl=en"]


def test_get_rapt_sync_appends_hl_en(monkeypatch):
    navigated: list[str] = []
    monkeypatch.setattr(browser, "safe_navigate", lambda p, url, **kw: navigated.append(url))
    monkeypatch.setattr(browser, "handle_reauth_sync", lambda *a, **kw: "rapt-token")

    assert browser.get_rapt_sync(object(), "/family/details", "pwd") == "rapt-token"
    assert navigated == ["https://myaccount.google.com/family/details?hl=en"]


def test_auth_steps_use_language_agnostic_challenge_and_submit_fallbacks(monkeypatch):
    from services import auth_steps

    clicked: list[str] = []

    class _Btn:
        def __init__(self, name: str):
            self.name = name

    def fake_safe_ele(page, selector, timeout=0):
        if selector == 'css:[data-challengetype="6"]':
            return _Btn("totp_choice")
        if selector == auth_steps.SEL_TOTP_INPUT:
            return _Btn("totp_input")
        if selector == 'css:button[type="submit"]':
            return _Btn("submit_btn")
        return None

    monkeypatch.setattr(auth_steps, "safe_url", lambda page: "https://accounts.google.com/v3/signin/challenge/selection")
    monkeypatch.setattr(auth_steps, "safe_ele", fake_safe_ele)
    monkeypatch.setattr(auth_steps, "safe_click", lambda el, page=None: clicked.append(el.name) or True)
    monkeypatch.setattr(auth_steps, "safe_input", lambda el, val, **kw: clicked.append(f"input:{el.name}") or True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)

    assert auth_steps.enter_totp(object(), "JBSWY3DPEHPK3PXP") is True
    assert clicked == ["totp_choice", "input:totp_input", "submit_btn"]


def test_enter_totp_clears_input_and_restricts_tel_fallback_to_google_accounts(monkeypatch):
    from services import auth_steps

    input_calls: list[tuple[str, bool]] = []
    sleeps: list[float] = []

    class _FakeInput:
        pass

    # 1. 在 payments.google.com 上不回退匹配 input[type="tel"]（避免误填 POSTAL_CODE）
    monkeypatch.setattr(
        auth_steps,
        "safe_url",
        lambda page: "https://payments.google.com/payments/u/0/embedded_settings",
    )
    monkeypatch.setattr(
        auth_steps,
        "safe_ele",
        lambda page, selector, timeout=0: _FakeInput() if 'input[type="tel"]' in selector else None,
    )
    assert auth_steps.enter_totp(object(), "JBSWY3DPEHPK3PXP") is False

    # 2. 在 accounts.google.com 上允许 tel 回退，临近 30 秒边界会短等，并用 clear_first=True 清空旧值
    monkeypatch.setattr(
        auth_steps,
        "safe_url",
        lambda page: "https://accounts.google.com/v3/signin/challenge/totp",
    )
    monkeypatch.setattr(
        auth_steps,
        "safe_ele",
        lambda page, selector, timeout=0: (
            _FakeInput()
            if 'input[type="tel"]' in selector or selector == 'css:button[type="submit"]'
            else None
        ),
    )
    monkeypatch.setattr(auth_steps.time, "time", lambda: 29.1)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda sec: sleeps.append(sec))
    monkeypatch.setattr(
        auth_steps,
        "safe_input",
        lambda el, val, **kw: input_calls.append((val, bool(kw.get("clear_first")))) or True,
    )
    monkeypatch.setattr(auth_steps, "safe_click", lambda el, page=None: True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)

    assert auth_steps.enter_totp(object(), "JBSWY3DPEHPK3PXP") is True
    assert len(input_calls) == 1
    assert len(input_calls[0][0]) == 6
    assert input_calls[0][1] is True
    assert any(sec >= 1.0 for sec in sleeps)


def test_build_chromium_options_docker_fingerprint_and_profile_fields():
    profile = SimpleNamespace(
        language="en-US",
        user_agent="",
        webrtc_disabled=True,
        screen_width=1920,
        screen_height=1080,
        proxy_type="http",
        proxy_host="127.0.0.1",
        proxy_port=7890,
    )

    co_docker = browser.build_chromium_options(
        45001,
        "/tmp/profile-a",
        profile,
        headless=False,
        in_docker=True,
        xvfb_screen="1440x900x24",
    )
    args_docker = set(co_docker.arguments)

    assert "--no-sandbox" in args_docker
    assert "--disable-blink-features=AutomationControlled" in args_docker
    assert "--use-gl=angle" in args_docker
    assert "--use-angle=swiftshader" in args_docker
    assert "--enable-unsafe-swiftshader" in args_docker
    assert "--enable-webgl" in args_docker
    assert "--ignore-gpu-blocklist" in args_docker
    assert "--window-size=1440,900" in args_docker
    assert "--window-position=0,0" in args_docker
    assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in args_docker
    assert "--proxy-server=http://127.0.0.1:7890" in args_docker

    co_local = browser.build_chromium_options(
        45002,
        "/tmp/profile-b",
        profile,
        headless=False,
        in_docker=False,
    )
    args_local = set(co_local.arguments)
    assert "--no-sandbox" not in args_local
    assert "--use-angle=swiftshader" not in args_local
    assert "--window-size=1920,1080" in args_local
