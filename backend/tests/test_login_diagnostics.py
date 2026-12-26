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
            "https://accounts.google.com/v3/signin/challenge/pwd",
            "",
            "Welcome Your password was changed 2 hours ago. Try again.",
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


@pytest.mark.parametrize(
    ("text", "expected_code"),
    [
        (
            "Choose a way to verify Use your phone or tablet to get a security code "
            "(even if it’s offline) Use your passkey",
            "account_abandoned",
        ),
        (
            "Choose a way to verify Use your phone to get a security code Try another way",
            "manual_verification_required",
        ),
        (
            "Choose a way to verify Get a verification code from the Google Authenticator app "
            "Use your passkey",
            "manual_verification_required",
        ),
    ],
)
def test_diagnose_selection_without_authenticator(text, expected_code):
    outcome = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/selection?TL=secret",
        "",
        text,
        has_totp=True,
        phase="challenge",
    )

    assert outcome is not None
    assert outcome.error_code == expected_code
    assert outcome.needs_manual is (expected_code != "account_abandoned")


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


def test_login_with_detail_rediagnoses_page_after_auto_recaptcha_success(monkeypatch):
    """自动打码通过后必须重新诊断页面，不能返回打码前的旧 captcha_required。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=sensitive",
        html="<div>owner.user517@gmail.com</div><iframe src='https://www.google.com/recaptcha/enterprise/anchor'></iframe>",
        text="Verify it's you Confirm you’re not a robot",
    )
    monkeypatch.setattr(browser, "wait_page_stable", lambda *args, **kwargs: True)
    monkeypatch.setattr(browser, "sleep_active_cancel", lambda *args, **kwargs: None)

    def fake_solve(p, **kwargs):
        p.url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=next"
        p.html = "<div>owner.user517@gmail.com</div><input type='password'>"
        p.text = "Welcome owneruser517@gmail.com Enter your password"
        return True

    monkeypatch.setattr(browser, "solve_recaptcha_if_enabled", fake_solve)
    monkeypatch.setattr(browser, "_has_password_input", lambda p: "challenge/pwd" in p.url)

    def fake_enter_password(p, pwd, timeout=10):
        p.url = "https://myaccount.google.com/"
        p.html = "<meta content='owneruser517@gmail.com'>"
        p.text = "Welcome owneruser517@gmail.com"
        return True

    monkeypatch.setattr(browser, "enter_password", fake_enter_password)

    outcome = browser.login_with_detail(
        page,
        "Owner.User517@gmail.com",
        "secret-pass",
    )

    assert outcome.success is True
    assert outcome.error_code == ""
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


def test_login_waits_for_delayed_myaccount_identity_before_reusing_session(monkeypatch):
    class _DelayedIdentityPage(_FakeLoginPage):
        def __init__(self):
            super().__init__(url="about:blank", html="", text="")
            self.myaccount_reads = 0
            self._html = ""

        @property
        def html(self):
            if self.url.startswith("https://myaccount.google.com/"):
                self.myaccount_reads += 1
                if self.myaccount_reads >= 3:
                    return "<meta content='owneruser517@gmail.com'>"
            return self._html

        @html.setter
        def html(self, value):
            self._html = value

    page = _DelayedIdentityPage()
    steps: list[tuple[str, str, str]] = []
    polls: list[float] = []

    def _fake_navigate(p, target, **kw):
        p.navigated.append(target)
        if "myaccount.google.com" in target:
            p.url = "https://myaccount.google.com/?hl=en"

    monkeypatch.setattr(browser, "safe_navigate", _fake_navigate)
    monkeypatch.setattr(browser, "sleep_active_cancel", lambda sec, token=None: polls.append(sec))

    outcome = browser.login_with_detail(
        page,
        "Owner.User517@gmail.com",
        "secret-pass",
        on_step=lambda name, status, msg: steps.append((name, status, msg)),
    )

    assert outcome.success is True
    assert page.navigated == ["https://myaccount.google.com/?hl=en"]
    assert len(polls) == 2
    assert ("检查已有会话", "ok", "复用有效会话") in steps


def test_login_does_not_reuse_session_when_myaccount_shows_other_account(monkeypatch):
    page = _FakeLoginPage(url="about:blank", html="", text="")

    def _fake_navigate(p, target, **kw):
        p.navigated.append(target)
        if "myaccount.google.com" in target:
            p.url = "https://myaccount.google.com/"
            p.html = "<meta content='someone.else@gmail.com'>"
        elif "accounts.google.com/signin" in target:
            p.url = "https://accounts.google.com/v3/signin/identifier"
            p.html = ""
            p.text = "Sign in"

    monkeypatch.setattr(browser, "safe_navigate", _fake_navigate)
    monkeypatch.setattr(browser, "_MYACCOUNT_IDENTITY_WAIT_SECONDS", 0.0)
    monkeypatch.setattr(browser, "sleep_active_cancel", lambda *a, **kw: None)

    outcome = browser.login_with_detail(page, "Owner.User517@gmail.com", "secret-pass")

    assert outcome.success is False
    assert page.navigated == [
        "https://myaccount.google.com/?hl=en",
        "https://accounts.google.com/signin?hl=en",
    ]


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
    # 必须关闭 Chrome 自带的「登录 Chrome」(DICE 账号一致性)：
    # Google 登录可能返回 no_authorization_code，Chrome 端没有 refresh token 时
    # AccountReconcilor 会在浏览器重启后把网页端 Google 会话登出（SID=EXPIRED），
    # 导致每个后续操作都要重新登录。
    assert "--allow-browser-signin=false" in args_docker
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
    assert "--allow-browser-signin=false" in args_local


def test_diagnose_does_not_misclassify_recaptcha_script_or_authenticator_text():
    """challenge/dp、challenge/selection、challenge/totp 带 recaptcha 脚本或 Authenticator 文案不得误报。"""
    recaptcha_script_html = (
        '<script src="https://www.google.com/recaptcha/enterprise.js"></script>'
    )

    # 1. challenge/dp 带 recaptcha 脚本 → 应为设备推送确认，不是 captcha_required
    dp = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/dp?TL=abc",
        recaptcha_script_html,
        "2-Step Verification Open the YouTube app on Apple iPhone 58 Try another way",
        has_totp=True,
    )
    assert dp is not None
    assert dp.error_code == "manual_verification_required"
    assert "reCAPTCHA" not in dp.reason

    # 2. challenge/selection 带 recaptcha 脚本 + Google Authenticator 文案 → 验证方式选择，非 captcha/短信
    sel = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/selection?TL=abc",
        recaptcha_script_html,
        (
            "Choose how you want to sign in: "
            "Tap Yes on your phone or tablet "
            "Get a verification code from the Google Authenticator app "
            "Try another way"
        ),
        has_totp=True,
    )
    assert sel is not None
    assert sel.error_code == "manual_verification_required"
    assert "短信" not in sel.reason
    assert "reCAPTCHA" not in sel.reason

    # 3. challenge/totp 带 recaptcha 脚本 + "Get a verification code from the Google Authenticator app"
    #    配置了 TOTP 且无报错时返回 None（允许自动填 6 位码），不误报短信或 reCAPTCHA
    totp_ok = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/totp?TL=abc",
        recaptcha_script_html,
        "2-Step Verification Get a verification code from the Google Authenticator app Enter code",
        has_totp=True,
    )
    assert totp_ok is None

    # 4. challenge/totp 验证码错误仍准确识别
    totp_wrong = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/totp?TL=abc",
        recaptcha_script_html,
        "Get a verification code from the Google Authenticator app Wrong code. Try again.",
        has_totp=True,
    )
    assert totp_wrong is not None
    assert totp_wrong.error_code == "invalid_credentials"
    assert totp_wrong.step == "totp"

    # 5. challenge/pk 与 challenge/ootp 归为人工/可切换验证，而非 reCAPTCHA 或 TOTP
    for path in ("challenge/pk", "challenge/ootp"):
        res = browser.diagnose_google_login_state(
            f"https://accounts.google.com/v3/signin/{path}?TL=abc",
            recaptcha_script_html,
            "Use your passkey or security code",
            has_totp=True,
        )
        assert res is not None
        assert res.error_code == "manual_verification_required"

    # 6. 未知 challenge 路径内嵌 recaptcha 脚本仍会判为 captcha_required
    unknown_cap = browser.diagnose_google_login_state(
        "https://accounts.google.com/v3/signin/challenge/unknown?TL=abc",
        recaptcha_script_html,
        "Verify it's you",
        has_totp=True,
    )
    assert unknown_cap is not None
    assert unknown_cap.error_code == "captcha_required"


def test_auth_steps_url_classification_and_try_another_way_guards(monkeypatch):
    from services import auth_steps

    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/dp?TL=1") is True
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/pk?TL=1") is True
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/sms?TL=1") is True
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/ootp?TL=1") is True
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/totp?TL=1") is False
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/pwd?TL=1") is False
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/selection?TL=1") is False
    assert auth_steps.is_switchable_challenge_url("https://accounts.google.com/v3/signin/challenge/recaptcha?TL=1") is False
    assert auth_steps.is_selection_challenge_url("https://accounts.google.com/v3/signin/challenge/selection?TL=1") is True
    assert auth_steps.is_selection_challenge_url("https://accounts.google.com/v3/signin/challenge/choose?TL=1") is True

    js_called = []
    monkeypatch.setattr(auth_steps, "_click_try_another_way_js", lambda page: js_called.append(page.url) or "try another way")
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)

    # 默认在 totp / pwd / recaptcha / captcha 上拒绝点击
    for blocked in (
        "https://accounts.google.com/v3/signin/challenge/totp",
        "https://accounts.google.com/v3/signin/challenge/pwd",
        "https://accounts.google.com/v3/signin/challenge/recaptcha",
        "https://accounts.google.com/v3/signin/challenge/captcha",
    ):
        assert auth_steps.click_try_another_way(SimpleNamespace(url=blocked)) is False
    assert js_called == []

    # allow_on_non_switchable=True 允许 totp/pwd，但永远禁止 recaptcha/captcha
    assert auth_steps.click_try_another_way(
        SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/recaptcha"),
        allow_on_non_switchable=True,
    ) is False
    assert auth_steps.click_try_another_way(
        SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/totp"),
        allow_on_non_switchable=True,
    ) is True
    assert len(js_called) == 1


def test_enter_totp_switches_from_device_prompt_through_selection_to_totp(monkeypatch):
    """enter_totp 完整串联: challenge/dp -> Try another way -> selection(选 Authenticator) -> totp 提交。"""
    from services import auth_steps

    events: list[str] = []
    state = {"url": "https://accounts.google.com/v3/signin/challenge/dp?TL=1"}

    class _Btn:
        def __init__(self, name: str):
            self.name = name

    class _FakePage:
        @property
        def url(self):
            return state["url"]

        def run_js(self, script: str):
            if "try another way" in script:
                assert "challenge/dp" in state["url"]
                events.append("js:try_another_way")
                state["url"] = "https://accounts.google.com/v3/signin/challenge/selection?TL=1"
                return "try another way"
            if 'data-challengetype="6"' in script:
                assert "challenge/selection" in state["url"]
                assert "even if it's offline" in script
                events.append("js:select_authenticator")
                state["url"] = "https://accounts.google.com/v3/signin/challenge/totp?TL=1"
                return "data-challengetype=6"
            return ""

    def fake_safe_ele(page, selector, timeout=0):
        if "challenge/totp" in state["url"] and selector == auth_steps.SEL_TOTP_INPUT:
            return _Btn("totp_input")
        if "challenge/totp" in state["url"] and selector == 'css:button[type="submit"]':
            return _Btn("totp_next")
        return None

    monkeypatch.setattr(auth_steps, "safe_ele", fake_safe_ele)
    monkeypatch.setattr(auth_steps, "safe_input", lambda el, val, **kw: events.append(f"input:{len(val)}") or True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda el, page=None: events.append(f"click:{el.name}") or True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)
    monkeypatch.setattr(auth_steps.time, "time", lambda: 10.0)

    assert auth_steps.enter_totp(_FakePage(), "JBSWY3DPEHPK3PXP") is True
    assert events == [
        "js:try_another_way",
        "js:select_authenticator",
        "input:6",
        "click:totp_next",
    ]


def test_login_auto_switches_from_dp_with_recaptcha_script_to_2fa_and_succeeds(monkeypatch):
    """端到端回归（对应老板 3 张截图）：pwd -> dp(带 recaptcha 脚本) -> selection -> totp -> myaccount 成功。"""
    recaptcha_html = '<script src="https://www.google.com/recaptcha/enterprise.js"></script>'
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/pwd?TL=abc",
        html="<div>test.user@gmail.com</div><input type='password'>",
        text="Welcome test.user@gmail.com Enter your password",
    )
    steps: list[tuple[str, str, str]] = []
    actions: list[str] = []

    monkeypatch.setattr(browser, "safe_navigate", lambda p, target, **kw: p.navigated.append(target))
    monkeypatch.setattr(browser, "_has_password_input", lambda p: "challenge/pwd" in p.url)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser.time, "sleep", lambda *a: None)

    def fake_enter_password(p, pwd, timeout=10):
        actions.append("enter_password")
        p.url = "https://accounts.google.com/v3/signin/challenge/dp?TL=abc&checkConnection=youtube%3A164"
        p.html = f"<div>test.user@gmail.com</div>{recaptcha_html}"
        p.text = (
            "2-Step Verification test.user@gmail.com 58 "
            "Open the YouTube app on Apple iPhone 15 Pro Max Try another way"
        )
        return True

    def fake_click_try_another_way(p):
        actions.append("try_another_way")
        p.url = "https://accounts.google.com/v3/signin/challenge/selection?TL=abc"
        p.html = f"<div>test.user@gmail.com</div>{recaptcha_html}"
        p.text = (
            "2-Step Verification Choose how you want to sign in: "
            "Tap Yes on your phone or tablet "
            "Use your phone or tablet to get a security code (even if it's offline) "
            "Get a verification code from the Google Authenticator app "
            "Use your passkey Try another way"
        )
        return True

    def fake_select_auth(p, timeout=3.0):
        actions.append("select_authenticator")
        p.url = "https://accounts.google.com/v3/signin/challenge/totp?TL=abc"
        p.html = f"<div>test.user@gmail.com</div>{recaptcha_html}"
        p.text = (
            "2-Step Verification Get a verification code from the Google Authenticator app "
            "Enter code Try another way Next"
        )
        return True

    def fake_enter_totp(p, secret, timeout=5):
        actions.append("enter_totp")
        assert secret == "JBSWY3DPEHPK3PXP"
        p.url = "https://myaccount.google.com/"
        p.html = "<meta content='test.user@gmail.com'>"
        p.text = "Welcome test.user@gmail.com"
        return True

    monkeypatch.setattr(browser, "enter_password", fake_enter_password)
    monkeypatch.setattr(browser, "click_try_another_way", fake_click_try_another_way)
    monkeypatch.setattr(browser, "select_authenticator_option", fake_select_auth)
    monkeypatch.setattr(browser, "enter_totp", fake_enter_totp)

    outcome = browser.login_with_detail(
        page,
        "test.user@gmail.com",
        "secret-pass",
        totp_secret="JBSWY3DPEHPK3PXP",
        on_step=lambda name, status, msg: steps.append((name, status, msg)),
    )

    assert outcome.success is True
    assert actions == ["enter_password", "try_another_way", "select_authenticator", "enter_totp"]
    assert page.navigated == []
    step_names = [s[0] for s in steps]
    assert "切换 2FA 验证" in step_names
    assert "选择 2FA 验证方式" in step_names
    assert "提交 2FA 验证码" in step_names


def test_login_resumes_directly_from_challenge_dp_with_text_only_identity(monkeypatch):
    """断点续登：当前停在 challenge/dp 且邮箱仅在可见文本中出现时，直接切 2FA 完成登录。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/dp?TL=resume1",
        html='<script src="https://www.google.com/recaptcha/enterprise.js"></script>',
        text="2-Step Verification test.user@gmail.com Open the YouTube app Try another way",
    )
    monkeypatch.setattr(browser, "safe_navigate", lambda p, target, **kw: p.navigated.append(target))
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser.time, "sleep", lambda *a: None)

    def fake_click_try(p):
        p.url = "https://accounts.google.com/v3/signin/challenge/selection?TL=resume1"
        return True

    def fake_select(p, timeout=3.0):
        p.url = "https://accounts.google.com/v3/signin/challenge/totp?TL=resume1"
        return True

    def fake_totp(p, secret, timeout=5):
        p.url = "https://myaccount.google.com/"
        p.html = "test.user@gmail.com"
        return True

    monkeypatch.setattr(browser, "click_try_another_way", fake_click_try)
    monkeypatch.setattr(browser, "select_authenticator_option", fake_select)
    monkeypatch.setattr(browser, "enter_totp", fake_totp)

    outcome = browser.login_with_detail(
        page,
        "test.user@gmail.com",
        "secret-pass",
        totp_secret="JBSWY3DPEHPK3PXP",
    )
    assert outcome.success is True
    assert page.navigated == []


def test_finish_login_without_totp_secret_does_not_click_try_another_way(monkeypatch):
    """未配置 TOTP 密钥时遇到 challenge/dp 不乱点 Try another way，干净报 manual_verification_required。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/dp?TL=nototp",
        html='<script src="https://www.google.com/recaptcha/enterprise.js"></script>',
        text="2-Step Verification Open the YouTube app 58 Try another way",
    )
    clicked = []
    now = {"t": 100.0}

    def fake_sleep(sec):
        now["t"] += max(sec, 0.5)

    monkeypatch.setattr(browser.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(browser.time, "sleep", fake_sleep)
    monkeypatch.setattr(browser, "click_try_another_way", lambda p: clicked.append(True) or True)

    outcome = browser._finish_login_with_diagnosis(page, "user@gmail.com", totp_secret="", timeout=10.0)
    assert outcome.success is False
    assert outcome.error_code == "manual_verification_required"
    assert "reCAPTCHA" not in outcome.reason
    assert clicked == []


def test_finish_login_retries_wrong_code_with_newly_computed_code(monkeypatch):
    """TOTP 页显示 Wrong code 时，重新计算一个新的验证码重试，成功则完成登录。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/totp?TL=wrong-code",
        html='<input id="totpPin" name="totpPin">',
        text="Get a verification code from the Google Authenticator app Enter code",
    )
    now = {"t": 100.0}
    calls: list[float] = []

    def fake_sleep(sec):
        now["t"] += max(sec, 0.5)

    def fake_enter_totp(p, secret, timeout=5):
        calls.append(now["t"])
        if len(calls) == 1:
            # 第一次提交被 Google 判定错误（页面显示 Wrong code）
            p.text = "Get a verification code from the Google Authenticator app Wrong code. Try again."
            return True
        p.url = "https://myaccount.google.com/?hl=en"
        p.html = "<meta content='user@gmail.com'>"
        p.text = "Welcome user@gmail.com"
        return True

    monkeypatch.setattr(browser.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(browser.time, "sleep", fake_sleep)
    monkeypatch.setattr(browser, "enter_totp", fake_enter_totp)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)

    outcome = browser._finish_login_with_diagnosis(
        page,
        "user@gmail.com",
        totp_secret="JBSWY3DPEHPK3PXP",
        timeout=10.0,
    )
    assert outcome.success is True
    # 首次提交失败后，等待 2.5 秒防抖并重算新验证码重试一次
    assert len(calls) == 2
    assert calls[1] - calls[0] >= 2.5


def test_finish_login_wrong_code_twice_returns_invalid_credentials(monkeypatch):
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/totp?TL=wrong-code",
        html='<input id="totpPin" name="totpPin">',
        text="Get a verification code from the Google Authenticator app Enter code",
    )
    now = {"t": 100.0}
    calls = []

    def fake_sleep(sec):
        now["t"] += max(sec, 0.5)

    def fake_enter_totp(p, secret, timeout=5):
        calls.append(True)
        p.text = "Get a verification code from the Google Authenticator app Wrong code. Try again."
        return True

    monkeypatch.setattr(browser.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(browser.time, "sleep", fake_sleep)
    monkeypatch.setattr(browser, "enter_totp", fake_enter_totp)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)

    outcome = browser._finish_login_with_diagnosis(
        page,
        "user@gmail.com",
        totp_secret="JBSWY3DPEHPK3PXP",
        timeout=10.0,
    )
    assert outcome.success is False
    assert outcome.error_code == "invalid_credentials"
    assert outcome.step == "totp"
    assert len(calls) == 2


def test_finish_login_selection_without_authenticator_terminates_cleanly(monkeypatch):
    """selection 页展开后仍无 Authenticator 时按废弃号立即终止。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/selection?TL=noauth",
        html='<script src="https://www.google.com/recaptcha/enterprise.js"></script>',
        text="Choose how you want to sign in: Tap Yes on your phone Try another way",
    )
    try_clicks = []
    now = {"t": 100.0}

    def fake_sleep(sec):
        now["t"] += max(sec, 0.5)

    monkeypatch.setattr(browser.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(browser.time, "sleep", fake_sleep)
    monkeypatch.setattr(browser, "select_authenticator_option", lambda p, timeout=2.0: False)
    monkeypatch.setattr(browser, "click_try_another_way", lambda p: try_clicks.append(p.url) or True)

    outcome = browser._finish_login_with_diagnosis(
        page,
        "user@gmail.com",
        totp_secret="JBSWY3DPEHPK3PXP",
        timeout=20.0,
    )
    assert outcome.success is False
    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False
    # 同一 selection URL 至多尝试点击一次 Try another way
    assert len(try_clicks) == 1


def test_finish_login_selection_without_authenticator_marks_abandoned_immediately():
    """截图场景：只提供手机离线安全码和 Passkey，无 Try another way，直接判废弃号。"""
    page = _FakeLoginPage(
        url="https://accounts.google.com/v3/signin/challenge/selection?TL=no2fa",
        html="",
        text=(
            "Verify it's you Choose a way to verify "
            "Use your phone or tablet to get a security code (even if it’s offline) "
            "Use your passkey"
        ),
    )

    outcome = browser._finish_login_with_diagnosis(
        page,
        "user@gmail.com",
        totp_secret="JBSWY3DPEHPK3PXP",
        timeout=5.0,
    )

    assert outcome.success is False
    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False


def test_selection_without_authenticator_expands_more_ways_and_handles_all_languages():
    from services import auth_steps

    class LocalizedSelectionPage:
        def run_js(self, script: str):
            if "document.body" in script and "innerText" in script:
                return "Vyberte způsob ověření Použít váš klíč passkey"
            return (
                '{"authenticator":false,"more_ways":false,'
                '"challenge_options":2,"non_auth_options":2}'
            )

    url = "https://accounts.google.com/v3/signin/challenge/selection?TL=localized"
    assert auth_steps.selection_without_authenticator(
        LocalizedSelectionPage(),
        url,
    ) is True

    with_try = _FakeLoginPage(
        url=url,
        html="",
        text="Choose a way to verify Use your phone to get a security code Try another way",
    )
    assert auth_steps.selection_without_authenticator(with_try, url) is False
    assert auth_steps.selection_without_authenticator(with_try, url, expanded=True) is True

    with_authenticator = _FakeLoginPage(
        url=url,
        html="",
        text="Choose a way to verify Get a verification code from the Google Authenticator app",
    )
    assert auth_steps.selection_without_authenticator(with_authenticator, url) is False


def test_selection_without_authenticator_waits_for_rendered_page():
    from services import auth_steps

    class LoadingSelectionPage:
        def run_js(self, script: str):
            if "document.body" in script and "innerText" in script:
                return "Choose a way to verify Use your passkey"
            return (
                '{"ready":false,"busy":true,"authenticator":false,'
                '"more_ways":false,"challenge_options":1,"non_auth_options":1}'
            )

    url = "https://accounts.google.com/v3/signin/challenge/selection?TL=loading"
    assert auth_steps.selection_without_authenticator(
        LoadingSelectionPage(),
        url,
    ) is False


def test_handle_reauth_sync_switches_dp_to_2fa_and_extracts_rapt(monkeypatch):
    """handle_reauth_sync 遇到 challenge/dp 时自动切到 2FA 并提取 rapt。"""
    state = {"url": "https://accounts.google.com/v3/signin/challenge/dp?TL=reauth"}
    page = SimpleNamespace()
    actions: list[str] = []

    monkeypatch.setattr(browser, "safe_url", lambda p: state["url"])
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser, "enter_password", lambda *a, **kw: actions.append("pwd") or False)

    def fake_switch(p, secret):
        if "challenge/dp" in state["url"]:
            actions.append("dp->selection")
            state["url"] = "https://accounts.google.com/v3/signin/challenge/selection?TL=reauth"
            return "clicked_try_another_way"
        if "challenge/selection" in state["url"]:
            actions.append("selection->totp")
            state["url"] = "https://accounts.google.com/v3/signin/challenge/totp?TL=reauth"
            return "selected_authenticator"
        if "challenge/totp" in state["url"]:
            actions.append("totp->rapt")
            state["url"] = "https://myaccount.google.com/family/remove/g/1?rapt=RAPT_OK_123"
            return "totp_submitted"
        return ""

    monkeypatch.setattr(browser, "switch_challenge_to_totp", fake_switch)

    rapt = browser.handle_reauth_sync(page, "pwd", "JBSWY3DPEHPK3PXP")
    assert rapt == "RAPT_OK_123"
    assert actions == ["dp->selection", "selection->totp", "totp->rapt"]


def test_login_resumes_from_selfie_precollection_clicks_not_now_and_succeeds(monkeypatch):
    """停留在 Selfie for sign-in 引导页时，不得误判已登录，应断点续接点击 Not now 后完成登录。"""
    page = _FakeLoginPage(
        url=(
            "https://myaccount.google.com/verification/selfie/precollection"
            "?ef=2&immf=false&hl=en&next=https://accounts.google.com/ServiceLogin&pli=1"
        ),
        html=(
            '<div class="VfPpkd-LgbsSe" jsname="LgbsSe" jsaction="click:cOuCgd">'
            '<span aria-hidden="true">Not now</span></div>'
            '<div>testuser@gmail.com</div>'
        ),
        text="Add a selfie for sign-in\ntestuser@gmail.com\nContinue\nNot now",
    )
    skip_clicks: list[str] = []

    monkeypatch.setattr(browser, "safe_navigate", lambda p, target, **kw: p.navigated.append(target))
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser.time, "sleep", lambda sec: None)

    def fake_skip(p):
        skip_clicks.append(p.url)
        p.url = "https://myaccount.google.com/?utm_source=sign_in_no_continue"
        p.html = "<meta content='testuser@gmail.com'>"
        p.text = "Welcome testuser@gmail.com"
        return "Not now"

    monkeypatch.setattr(browser, "_click_login_skip", fake_skip)

    outcome = browser.login_with_detail(page, "test.user@gmail.com", "secret-pass")

    assert outcome.success is True
    assert len(skip_clicks) == 1
    assert "verification/selfie/precollection" in skip_clicks[0]
    assert page.navigated == []


def test_login_existing_session_check_skips_selfie_interstitial(monkeypatch):
    """访问 myaccount.google.com 被重定向到 Selfie 引导页时，自动跳过并完成登录。"""
    page = _FakeLoginPage(url="about:blank", html="", text="")
    skip_clicks: list[str] = []

    def fake_navigate(p, target, **kw):
        p.navigated.append(target)
        if "myaccount.google.com" in target:
            p.url = (
                "https://myaccount.google.com/verification/selfie/precollection"
                "?hl=en&next=https://accounts.google.com/ServiceLogin"
            )
            p.html = "<div>testuser@gmail.com Not now</div>"
            p.text = "Add a selfie for sign-in testuser@gmail.com Not now"

    def fake_skip(p):
        skip_clicks.append(p.url)
        p.url = "https://myaccount.google.com/"
        p.html = "<meta content='testuser@gmail.com'>"
        p.text = "Welcome testuser@gmail.com"
        return "Not now"

    monkeypatch.setattr(browser, "safe_navigate", fake_navigate)
    monkeypatch.setattr(browser, "_click_login_skip", fake_skip)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser.time, "sleep", lambda sec: None)

    outcome = browser.login_with_detail(page, "test.user@gmail.com", "secret-pass")

    assert outcome.success is True
    assert len(skip_clicks) == 1
    assert not any("accounts.google.com/signin" in u for u in page.navigated)
