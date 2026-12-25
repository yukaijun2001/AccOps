"""noCaptcha reCAPTCHA 自动打码与系统设置测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from routers import settings as settings_router
from services import recaptcha_solver as solver
from services import runtime_config


def test_build_token_payload_for_normal_and_enterprise_v3():
    normal = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000001",
        size="normal",
        enterprise=False,
        action="login",
        title="Sign in - Google Accounts",
        referer="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc",
        user_agent="Mozilla/5.0 Chrome/131",
    )
    payload = solver._build_token_payload(normal)
    assert payload["sitekey"] == normal.sitekey
    assert payload["referer"] == normal.referer
    assert payload["size"] == "normal"
    assert payload["title"] == "Sign in - Google Accounts"
    assert payload["internal"] is False
    assert payload["user_agent"] == normal.user_agent
    assert "action" not in payload

    enterprise = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000002",
        size="invisible",
        enterprise=True,
        action="email_login",
        title="Login",
        referer="https://example.com/",
        hl="en",
        sa="signin",
        s="opaque-session-value",
    )
    payload = solver._build_token_payload(enterprise)
    assert payload["size"] == "invisible"
    assert payload["action"] == "email_login"
    assert payload["hl"] == "en"
    assert payload["sa"] == "signin"
    assert payload["s"] == "opaque-session-value"
    assert "user_agent" not in payload
    assert "hl" not in solver._build_token_payload(normal)
    assert "sa" not in solver._build_token_payload(normal)
    assert "s" not in solver._build_token_payload(normal)


def test_parse_token_response_requires_status_and_token():
    token = solver._parse_token_response({
        "status": 1,
        "msg": "验证成功",
        "id": "req-1",
        "cost": "1230ms",
        "data": {"token": "token-value", "user_agent": "UA", "sec_ch_ua": '"Chromium";v="131"'},
    })
    assert token.token == "token-value"
    assert token.request_id == "req-1"
    assert token.cost == "1230ms"
    assert token.user_agent == "UA"

    with pytest.raises(ValueError, match="余额不足"):
        solver._parse_token_response({"status": -2, "msg": "余额不足"})
    with pytest.raises(ValueError, match="缺少 token"):
        solver._parse_token_response({"status": 1, "data": {}})


def test_detect_challenge_from_recaptcha_iframe_probe(monkeypatch):
    page = SimpleNamespace(
        url="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=full-url",
        html="",
        run_js=lambda _script: {
            "present": True,
            "sitekey": "6LctestSiteKey00000000000000000000003",
            "size": "invisible",
            "enterprise": True,
            "action": "login",
            "hl": "en",
            "sa": "signin",
            "s": "opaque-session-value",
            "title": "Sign in - Google Accounts",
            "user_agent": "Mozilla/5.0 Chrome/131",
        },
    )
    monkeypatch.setattr(solver, "NOCAPTCHA_PROBE_WAIT_SECONDS", 0.01)
    challenge = solver._detect_challenge(page)
    assert challenge is not None
    assert challenge.sitekey == "6LctestSiteKey00000000000000000000003"
    assert challenge.size == "invisible"
    assert challenge.enterprise is True
    assert challenge.action == "login"
    assert challenge.hl == "en"
    assert challenge.sa == "signin"
    assert challenge.s == "opaque-session-value"
    assert challenge.referer == page.url


def test_request_token_posts_documented_enterprise_request(monkeypatch):
    challenge = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000003",
        size="invisible",
        enterprise=True,
        action="login",
        title="Sign in - Google Accounts",
        referer="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc",
        user_agent="Mozilla/5.0 Chrome/131",
        hl="en",
        sa="signin",
        s="opaque-session-value",
    )
    captured: dict[str, object] = {}

    class FakeResponse:
        status_code = 200

        def json(self):
            return {
                "status": 1,
                "id": "req-1",
                "cost": "1000ms",
                "data": {"token": "token-1", "user_agent": challenge.user_agent},
            }

    class FakeClient:
        def __init__(self, **kwargs):
            captured["timeout"] = kwargs["timeout"]

        def post(self, url, **kwargs):
            captured["url"] = url
            captured.update(kwargs)
            return FakeResponse()

        def close(self):
            captured["closed"] = True

    monkeypatch.setattr(solver.httpx, "Client", FakeClient)
    monkeypatch.setattr(solver, "register_httpx_client_cancel", lambda _client, _token: lambda: None)

    token = solver._request_token(challenge, "user-token")

    assert token.token == "token-1"
    assert captured["url"] == solver.NOCAPTCHA_ENTERPRISE_URL
    assert captured["headers"]["User-Token"] == "user-token"
    assert captured["headers"]["Content-Type"] == "application/json"
    assert captured["json"]["sitekey"] == challenge.sitekey
    assert captured["json"]["size"] == "invisible"
    assert captured["json"]["action"] == "login"
    assert captured["json"]["hl"] == "en"
    assert captured["json"]["sa"] == "signin"
    assert captured["json"]["s"] == "opaque-session-value"
    assert captured["json"]["internal"] is False
    assert captured["json"]["timeout"] == 50
    assert captured["timeout"].connect == 10.0
    assert captured["timeout"].read == 75.0
    assert captured["closed"] is True


def test_transient_request_timeout_retries_once_then_succeeds(monkeypatch):
    challenge = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000045",
        size="normal",
        enterprise=True,
        action="signin",
        title="Sign in - Google Accounts",
        referer="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc",
    )
    attempts: list[str] = []
    sleeps: list[float] = []
    steps: list[tuple[str, str, str]] = []
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda _key: True)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda _key: "user-token")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: challenge)
    monkeypatch.setattr(solver, "NOCAPTCHA_RETRY_DELAY_SECONDS", 0.25)

    def fake_request(_challenge, _api_key, *, cancel_token=None):
        attempts.append("request")
        if len(attempts) == 1:
            raise solver.httpx.ReadTimeout("The read operation timed out")
        return solver.NoCaptchaToken(token="retry-token", request_id="retry-ok")

    monkeypatch.setattr(solver, "_request_token", fake_request)
    monkeypatch.setattr(
        solver,
        "_inject_token",
        lambda *_args, **_kwargs: {"textareas": 1, "callbacks": 1},
    )
    monkeypatch.setattr(solver, "_wait_for_challenge_transition", lambda *_a, **_kw: True)
    monkeypatch.setattr(solver, "sleep_active_cancel", lambda seconds, _token=None: sleeps.append(seconds))

    assert solver.solve_recaptcha_if_enabled(
        "fake-page",
        on_step=lambda *args: steps.append(args),
    ) is True
    assert len(attempts) == 2
    assert sleeps == [0.25]
    assert any("请求超时" in message and "重试（2/2）" in message for _, _, message in steps)


def test_transient_request_failure_stops_after_configured_attempts(monkeypatch):
    challenge = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000046",
        size="normal",
        enterprise=True,
        action="signin",
        title="Sign in - Google Accounts",
        referer="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc",
    )
    attempts: list[str] = []
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda _key: True)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda _key: "user-token")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: challenge)
    monkeypatch.setattr(solver, "NOCAPTCHA_RETRY_DELAY_SECONDS", 0)
    monkeypatch.setattr(solver, "sleep_active_cancel", lambda *_args, **_kwargs: None)

    def fake_request(_challenge, _api_key, *, cancel_token=None):
        attempts.append("request")
        raise solver._NoCaptchaTransientError("noCaptcha 服务暂时不可用（HTTP 503）")

    monkeypatch.setattr(solver, "_request_token", fake_request)

    assert solver.solve_recaptcha_if_enabled("fake-page") is False
    assert len(attempts) == solver.NOCAPTCHA_REQUEST_ATTEMPTS


def test_parse_token_response_marks_only_transient_business_errors_retryable():
    with pytest.raises(solver._NoCaptchaTransientError, match="系统繁忙"):
        solver._parse_token_response({"status": -1, "msg": "系统繁忙，请稍后重试"})

    with pytest.raises(ValueError, match="余额不足") as exc_info:
        solver._parse_token_response({"status": -2, "msg": "余额不足"})
    assert not isinstance(exc_info.value, solver._NoCaptchaTransientError)


def test_sitekey_html_fallback_and_google_html_unescape(monkeypatch):
    raw = (
        '<iframe src="https://www.google.com/recaptcha/enterprise/anchor?'
        'ar=1&amp;k=6LctestSiteKey00000000000000000000004&amp;size=normal"></iframe>'
    )
    page = SimpleNamespace(
        url="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=x",
        html=raw,
        run_js=lambda _script: {},
    )
    monkeypatch.setattr(solver, "NOCAPTCHA_PROBE_WAIT_SECONDS", 0.01)
    monkeypatch.setattr(solver, "sleep_active_cancel", lambda *_a, **_kw: None)
    challenge = solver._detect_challenge(page)
    assert challenge is not None
    assert challenge.sitekey == "6LctestSiteKey00000000000000000000004"


def test_disabled_solver_keeps_original_manual_flow(monkeypatch):
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda key: False)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda key: "should-not-matter")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: (_ for _ in ()).throw(AssertionError("不应探测")))
    assert solver.solve_recaptcha_if_enabled(object()) is False


def test_enabled_without_token_reports_and_falls_back(monkeypatch):
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda key: True)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda key: "   ")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: (_ for _ in ()).throw(AssertionError("无 token 不应探测")))
    steps: list[tuple[str, str, str]] = []
    assert solver.solve_recaptcha_if_enabled(
        object(),
        task_label="登录",
        on_step=lambda *args: steps.append(args),
    ) is False
    assert any("未配置" in item[2] and "人工接管" in item[2] for item in steps)


def test_solver_success_requests_token_injects_and_emits_progress(monkeypatch):
    challenge = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000005",
        size="invisible",
        enterprise=True,
        action="login",
        title="Login",
        referer="https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc",
        user_agent="UA",
    )
    calls: dict[str, object] = {}
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda key: True)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda key: "user-token")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: challenge)

    def fake_request(actual, api_key, *, cancel_token=None):
        calls["request"] = (actual, api_key)
        return solver.NoCaptchaToken(token="one-time-token", request_id="req", cost="1.2s")

    monkeypatch.setattr(solver, "_request_token", fake_request)
    monkeypatch.setattr(
        solver,
        "_inject_token",
        lambda page, actual, token: calls.setdefault("inject", (actual, token)) and {"textareas": 1, "callbacks": 1},
    )
    monkeypatch.setattr(solver, "_wait_for_challenge_transition", lambda *a, **kw: True)
    steps: list[tuple[str, str, str]] = []
    assert solver.solve_recaptcha_if_enabled(
        "fake-page",
        task_label="改美区",
        on_step=lambda *args: steps.append(args),
    ) is True
    assert calls["request"] == (challenge, "user-token")
    assert calls["inject"] == (challenge, "one-time-token")
    assert any(status == "ok" and "通过人机验证" in msg for _, status, msg in steps)
    assert all("one-time-token" not in msg for _, _, msg in steps)


def test_api_failure_keeps_manual_fallback(monkeypatch):
    challenge = solver.RecaptchaChallenge(
        sitekey="6LctestSiteKey00000000000000000000006",
        size="normal",
        enterprise=False,
        action="",
        title="Login",
        referer="https://accounts.google.com/",
    )
    monkeypatch.setattr(solver.runtime_config, "get_bool", lambda key: True)
    monkeypatch.setattr(solver.runtime_config, "get_str", lambda key: "bad-token")
    monkeypatch.setattr(solver, "_detect_challenge", lambda _page: challenge)
    attempts: list[str] = []

    def fail_request(*_args, **_kwargs):
        attempts.append("request")
        raise ValueError("余额不足")

    monkeypatch.setattr(solver, "_request_token", fail_request)
    steps: list[tuple[str, str, str]] = []
    assert solver.solve_recaptcha_if_enabled(
        object(),
        on_step=lambda *args: steps.append(args),
    ) is False
    assert attempts == ["request"]
    assert any(status == "fail" and "余额不足" in msg and "人工接管" in msg for _, status, msg in steps)


def test_browser_wait_continues_after_auto_solve(monkeypatch):
    from services import browser

    state = {"url": "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=x"}
    captcha = browser.LoginOutcome(
        success=False,
        reason="reCAPTCHA",
        error_code="captcha_required",
        step="password",
        url="https://accounts.google.com/v3/signin/challenge/recaptcha",
        needs_manual=True,
    )
    monkeypatch.setattr(browser, "_wait_for_login_success", lambda *a, **kw: False)
    monkeypatch.setattr(
        browser,
        "_has_password_input",
        lambda _page: "challenge/pwd" in state["url"],
    )
    monkeypatch.setattr(
        browser,
        "_page_text_snapshot",
        lambda _page: (state["url"], "<html></html>", "Verify it's you reCAPTCHA"),
    )
    monkeypatch.setattr(browser, "diagnose_google_login_state", lambda *a, **kw: (
        captcha if "recaptcha" in state["url"] else None
    ))

    def fake_solve(*a, **kw):
        state["url"] = "https://accounts.google.com/v3/signin/challenge/pwd?TL=x"
        return True

    monkeypatch.setattr(browser, "solve_recaptcha_if_enabled", fake_solve)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(browser, "sleep_active_cancel", lambda *a, **kw: None)

    wait_state, blocker = browser._wait_for_password_or_blocker(
        object(),
        "user@example.com",
        has_totp=False,
        timeout=1.0,
        on_step=lambda *a: None,
    )
    assert wait_state == "password"
    assert blocker is None


def test_payments_reauth_blocker_returns_to_loop_after_auto_solve(monkeypatch):
    from services.automation.core import payments_ops

    surface = SimpleNamespace(url="https://accounts.google.com/v3/signin/challenge/recaptcha")
    monkeypatch.setattr(payments_ops, "_surfaces", lambda _page: [surface])
    monkeypatch.setattr(payments_ops, "_is_accounts_google_auth_url", lambda url: "accounts.google.com" in url)
    monkeypatch.setattr(payments_ops, "_visible_text", lambda _surface: "reCAPTCHA")
    monkeypatch.setattr(payments_ops, "_bring_auth_tab_to_front", lambda *a: None)
    monkeypatch.setattr(payments_ops, "_try_solve_recaptcha", lambda _surface, **kw: True)
    assert payments_ops._detect_reauth_blocker(object()) is None

    monkeypatch.setattr(payments_ops, "_try_solve_recaptcha", lambda _surface, **kw: False)
    blocker = payments_ops._detect_reauth_blocker(object())
    assert blocker is not None and blocker[0] == "captcha"


def test_runtime_config_and_settings_router_include_nocaptcha_fields(monkeypatch):
    assert runtime_config.KEYS["nocaptcha_enabled"].default == "false"
    assert runtime_config.KEYS["nocaptcha_api_key"].default == ""

    values = {
        "debug_mode": "false",
        "headless_mode": "false",
        "age_verify_enabled": "false",
        "auto_clean_storage": "true",
        "nocaptcha_enabled": "true",
        "default_sms_provider_id": "",
        "card_number": "",
        "card_expiry": "",
        "card_cvv": "",
        "card_zip": "",
        "cliproxy_base_url": "",
        "cliproxy_api_key": "",
        "nocaptcha_api_key": "token-123",
    }
    monkeypatch.setattr(
        settings_router.runtime_config,
        "get_bool",
        lambda key: values[key] == "true",
    )
    monkeypatch.setattr(settings_router.runtime_config, "get_str", lambda key: values[key])
    monkeypatch.setattr(settings_router.runtime_config, "get_int", lambda key, **kw: int(values.get(key, 1)))
    response = settings_router._build_response()
    assert response.nocaptcha_enabled is True
    assert response.nocaptcha_api_key == "token-123"

    written: dict[str, str] = {}
    monkeypatch.setattr(
        settings_router.runtime_config,
        "set_value",
        lambda key, value: written.__setitem__(key, value),
    )
    monkeypatch.setattr(settings_router, "_build_response", lambda: response)
    settings_router.update_settings(
        settings_router.SettingsUpdateRequest(
            nocaptcha_enabled=True,
            nocaptcha_api_key="new-token",
        )
    )
    assert written["nocaptcha_enabled"] == "true"
    assert written["nocaptcha_api_key"] == "new-token"
