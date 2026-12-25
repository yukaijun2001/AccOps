"""实时页面/流程识别、断连旧 Tab 自动重绑与改美区续跑回归测试。"""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from DrissionPage.errors import ElementLostError, PageDisconnectedError
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import app
from deps import verify_token
from models.database import get_db
from models.orm import Account, Base, BrowserProfile
from routers import browser as browser_router
from services import page_wait
from services.automation.core import payments_ops
from services.automation.types import ErrorCode
from services.browser import BrowserInstance, BrowserManager
from services.page_inspector import (
    PageTabSnapshot,
    classify_browser_tabs,
    classify_tab_state,
    sanitize_url_for_display,
    select_primary_tab,
)

# ── 1. page_inspector 流程与阶段分类 ──


def test_classify_payments_password_reauth_after_recaptcha():
    raw_url = (
        "https://accounts.google.com/v3/signin/challenge/pwd"
        "?TL=secret-token-123&authuser=0&cid=4"
        "&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue"
        "&rart=ANgoxsecret"
    )
    state = classify_browser_tabs(
        [PageTabSnapshot(tab_id="T1", url=raw_url, title="Sign in - Google Accounts", is_active=True)],
        profile_id=18,
        account_id=18,
        last_action="payments-country",
        running=True,
    )
    assert state.running is True
    assert state.flow == "payments_country"
    assert state.flow_label == "改美区流程"
    assert state.stage == "password"
    assert state.stage_label == "密码验证页"
    assert state.needs_manual is False
    assert state.can_auto_resume is True
    assert state.recommended_action == "payments-country"
    assert state.recommended_label == "我已完成验证，继续改美区"
    assert state.active_url == "https://accounts.google.com/v3/signin/challenge/pwd"
    assert "secret-token-123" not in state.active_url
    assert "ANgoxsecret" not in state.active_url
    assert "继续改美区" in state.summary


def test_classify_payments_close_profile_reauth_continue_prefers_close_flow():
    raw_url = (
        "https://accounts.google.com/v3/signin/challenge/pwd"
        "?TL=secret-close&authuser=0"
        "&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue"
        "&rart=ANgoxclose"
    )
    state = classify_browser_tabs(
        [PageTabSnapshot(tab_id="C1", url=raw_url, title="Sign in - Google Accounts", is_active=True)],
        profile_id=19,
        account_id=19,
        last_action="payments-close-profile",
        running=True,
    )

    assert state.flow == "payments_close_profile"
    assert state.flow_label == "关闭支付资料流程"
    assert state.stage == "password"
    assert state.recommended_action == "payments-close-profile"
    assert state.recommended_label == "我已完成验证，继续关闭支付资料"
    assert "关闭支付资料" in state.summary
    assert "改美区" not in state.summary
    assert state.active_url == "https://accounts.google.com/v3/signin/challenge/pwd"
    tab = classify_tab_state(
        PageTabSnapshot(tab_id="C1", url=raw_url, title="Sign in"),
        last_action="payments-close-profile",
    )
    assert tab.flow == "payments_close_profile"
    assert tab.continue_flow == "payments_close_profile"


def test_classify_payments_close_profile_reauth_without_continue_and_empty_tabs():
    raw_url = (
        "https://accounts.google.com/v3/signin/challenge/totp"
        "?TL=secret&rart=close-reauth"
    )
    tab = classify_tab_state(
        PageTabSnapshot(tab_id="C2", url=raw_url, title="2-Step Verification"),
        last_action="payments_close_profile",
    )
    assert tab.flow == "payments_close_profile"
    assert tab.stage == "totp"

    state = classify_browser_tabs(
        [],
        profile_id=19,
        account_id=19,
        last_action="payments_close_profile",
        running=True,
    )
    assert state.flow == "payments_close_profile"
    assert state.flow_label == "关闭支付资料流程"
    assert state.recommended_action == "payments-close-profile"
    assert state.recommended_label == "我已完成验证，继续关闭支付资料"


@pytest.mark.parametrize(
    ("url", "stage"),
    [
        ("https://payments.google.com/payments/u/0/wipeout?hl=en", "payments_close_profile"),
        ("https://payments.google.com/gp/w/u/0/home/settings?hl=en", "payments_settings"),
        ("https://ads.google.com/aw/settings/account?authuser=0", "ads_cancel"),
    ],
)
def test_close_profile_action_reclassifies_payments_hosts_without_breaking_country_flow(url, stage):
    tab = PageTabSnapshot(tab_id="P1", url=url, title="Google Payments")

    close_state = classify_browser_tabs(
        [tab],
        last_action="payments-close-profile",
        running=True,
    )
    assert close_state.flow == "payments_close_profile"
    assert close_state.stage == stage
    assert close_state.recommended_action == "payments-close-profile"
    assert close_state.recommended_label == "我已完成验证，继续关闭支付资料"

    country_state = classify_browser_tabs(
        [tab],
        last_action="payments-country",
        running=True,
    )
    assert country_state.flow == "payments_country"
    assert country_state.flow_label == "改美区流程"
    assert country_state.recommended_action == "payments-country"
    assert country_state.recommended_label == "我已完成验证，继续改美区"


def test_classify_recaptcha_and_nested_continue_password_change():
    nested = (
        "https://accounts.google.com/v3/signin/challenge/recaptcha"
        "?TL=abc&continue=https%3A%2F%2Faccounts.google.com%2FServiceLogin"
        "%3Fcontinue%3Dhttps%253A%252F%252Fmyaccount.google.com%252Fsigninoptions%252Fpassword"
    )
    state = classify_browser_tabs(
        [PageTabSnapshot(tab_id="T2", url=nested, title="Verify", is_active=True)],
        profile_id=9,
        account_id=9,
    )
    assert state.flow == "password_change"
    assert state.stage == "recaptcha"
    assert state.needs_manual is True
    assert state.can_auto_resume is False
    assert state.recommended_action == "password-change"
    assert state.recommended_label == "我已完成验证，继续改密"
    assert "人机验证" in state.summary


def test_classify_multi_tab_priority_and_cross_tab_flow_aggregation():
    tabs = [
        PageTabSnapshot(tab_id="B1", url="about:blank", title="New Tab"),
        PageTabSnapshot(
            tab_id="P1",
            url="https://payments.google.com/gp/w/u/0/home/settings",
            title="Google Payments",
        ),
        PageTabSnapshot(
            tab_id="A1",
            url="https://accounts.google.com/v3/signin/challenge/totp?TL=xyz",
            title="2-Step Verification",
        ),
    ]
    state = classify_browser_tabs(tabs, profile_id=3, account_id=3)
    assert state.tab_count == 3
    assert state.stage == "totp"
    assert state.flow == "payments_country"
    assert state.recommended_action == "payments-country"
    assert state.can_auto_resume is True
    primary = select_primary_tab(tabs)
    assert primary is not None and primary.tab_id == "A1"


def test_classify_myaccount_intro_is_not_logged_in_and_stopped_state():
    intro = classify_tab_state(
        PageTabSnapshot(tab_id="I1", url="https://myaccount.google.com/intro", title="Google Account"),
        last_action="login",
    )
    assert intro.flow != "logged_in"
    assert intro.stage != "ready"

    stopped = classify_browser_tabs([], profile_id=5, account_id=5, running=False)
    assert stopped.running is False
    assert stopped.recommended_action is None
    assert stopped.stage_label == "浏览器未启动"
    assert sanitize_url_for_display("https://accounts.google.com/signin?TL=secret#frag") == (
        "https://accounts.google.com/signin"
    )


# ── 2. page_wait 断连标签页快速退出 ──


def test_page_wait_fast_exits_on_dead_disconnected_tab(monkeypatch):
    class _DeadTab:
        tab_id = "CLOSED_TAB"
        tab_ids = ["LIVE_TAB"]
        states = SimpleNamespace(is_alive=False)

        def __init__(self):
            self.js_calls = 0
            self.ele_calls = 0
            self.get_calls = 0
            self.url_calls = 0

        @property
        def url(self):
            self.url_calls += 1
            raise PageDisconnectedError()

        def run_js(self, _script):
            self.js_calls += 1
            raise PageDisconnectedError()

        def ele(self, _selector, timeout=10):
            self.ele_calls += 1
            raise PageDisconnectedError()

        def get(self, _url):
            self.get_calls += 1
            raise PageDisconnectedError()

    slept: list[float] = []
    monkeypatch.setattr(page_wait.time, "sleep", lambda s: slept.append(s))

    dead = _DeadTab()
    assert page_wait.is_page_tab_dead(dead) is True
    assert page_wait.wait_page_stable(dead, timeout=15) is False
    assert dead.js_calls == 1
    assert page_wait.safe_ele(dead, "#identifierId", timeout=10, retries=3) is None
    assert dead.ele_calls == 1
    assert page_wait.safe_navigate(dead, "https://payments.google.com", min_wait=2.0) is False
    assert dead.get_calls == 1
    with pytest.raises(PageDisconnectedError):
        page_wait.safe_url(dead, retries=3)
    assert dead.url_calls == 1
    assert slept == []


def test_page_wait_still_retries_transient_element_lost(monkeypatch):
    class _RefreshingPage:
        tab_id = "LIVE"
        tab_ids = ["LIVE"]
        states = SimpleNamespace(is_alive=True)
        url = "https://accounts.google.com/v3/signin/challenge/pwd"

        def __init__(self):
            self.calls = 0

        def run_js(self, _script):
            return "complete"

        def ele(self, selector, timeout=10):
            self.calls += 1
            if self.calls == 1:
                raise ElementLostError()
            return f"found:{selector}"

    monkeypatch.setattr(page_wait.time, "sleep", lambda _s: None)
    page = _RefreshingPage()
    assert page_wait.safe_ele(page, 'css:input[type="password"]', retries=3) == 'found:css:input[type="password"]'
    assert page.calls == 2


# ── 3. BrowserManager 自动重绑存活 Tab + page-state API ──


def test_browser_manager_rebinds_disconnected_tab_and_tracks_last_action(monkeypatch):
    mgr = BrowserManager()

    class _DeadPage:
        tab_id = "OLD_CLOSED"
        tab_ids = ["LIVE_PWD"]
        states = SimpleNamespace(is_alive=False)
        process_id = 4242

        @property
        def url(self):
            raise PageDisconnectedError()

    class _LivePage:
        tab_id = "LIVE_PWD"
        tab_ids = ["LIVE_PWD"]
        states = SimpleNamespace(is_alive=True)
        process_id = 4242
        url = (
            "https://accounts.google.com/v3/signin/challenge/pwd"
            "?continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue"
        )

        def cookies(self, all_domains=True):
            return [{"name": "SID", "value": "val", "domain": ".google.com"}]

    live_page = _LivePage()
    activated: list[tuple[int, str]] = []
    connected_ports: list[int] = []

    monkeypatch.setattr(BrowserManager, "_check_alive", classmethod(lambda cls, inst: True))
    monkeypatch.setattr(
        BrowserManager,
        "_activate_best_cdp_tab",
        staticmethod(lambda port, last_action="": activated.append((port, last_action)) or "LIVE_PWD"),
    )
    monkeypatch.setattr(
        BrowserManager,
        "_connect_page_on_port",
        staticmethod(lambda port, old_page=None: connected_ports.append(port) or live_page),
    )

    inst = BrowserInstance(
        profile_id=18,
        page=_DeadPage(),
        account_id=18,
        pid=4242,
        port=23619,
    )
    mgr._instances[18] = inst
    assert mgr.acquire_activity(18, action="payments-country") is True
    assert inst.last_action == "payments-country"

    resolved = mgr.get_page(18)
    assert resolved is live_page
    assert inst.page is live_page
    assert activated == [(23619, "payments-country")]
    assert connected_ports == [23619]

    # 再次调用 get_page 命中存活快速路径，不会重复重连
    assert mgr.get_page(18) is live_page
    assert connected_ports == [23619]
    assert mgr.get_cookies(18) == {"SID": "val"}


def test_browser_page_state_endpoints(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()
    acc = Account(email="tester@gmail.com", password="enc")
    db.add(acc)
    db.flush()
    prof = BrowserProfile(name="tester", account_id=acc.id)
    db.add(prof)
    db.commit()

    mgr = BrowserManager()
    monkeypatch.setattr(BrowserManager, "_check_alive", classmethod(lambda cls, inst: True))
    monkeypatch.setattr(
        "services.browser.inspect_browser_instance",
        lambda **kw: classify_browser_tabs(
            [
                PageTabSnapshot(
                    tab_id="TAB1",
                    url=(
                        "https://accounts.google.com/v3/signin/challenge/pwd"
                        "?TL=tok&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue"
                    ),
                    title="Sign in",
                )
            ],
            profile_id=kw["profile_id"],
            account_id=kw["account_id"],
            last_action=kw["last_action"],
            running=kw["running"],
        ),
    )
    mgr._instances[prof.id] = BrowserInstance(
        profile_id=prof.id,
        page=SimpleNamespace(process_id=9999),
        account_id=acc.id,
        pid=9999,
        port=24001,
        state="waiting_manual",
        manual_reason="reCAPTCHA",
        last_action="payments-country",
    )

    def _override_db():
        try:
            yield db
        finally:
            pass

    monkeypatch.setattr(browser_router, "browser_manager", mgr)
    app.dependency_overrides[verify_token] = lambda: True
    app.dependency_overrides[get_db] = _override_db
    try:
        client = TestClient(app)
        r1 = client.get(f"/api/v1/browser-profiles/{prof.id}/page-state")
        assert r1.status_code == 200
        data1 = r1.json()
        assert data1["running"] is True
        assert data1["flow"] == "payments_country"
        assert data1["stage"] == "password"
        assert data1["recommended_action"] == "payments-country"
        assert data1["browser_state"] == "waiting_manual"

        r2 = client.get(f"/api/v1/browser-profiles/by-account/{acc.id}/page-state")
        assert r2.status_code == 200
        data2 = r2.json()
        assert data2["profile_id"] == prof.id
        assert data2["flow"] == "payments_country"
        assert data2["stage"] == "password"

        r3 = client.get("/api/v1/browser-profiles/by-account/99999/page-state")
        assert r3.status_code == 200
        assert r3.json()["running"] is False
    finally:
        app.dependency_overrides.clear()
        db.close()


# ── 4. payments_ops 保留重验证现场续跑 + CAPTCHA_REQUIRED 错误码 ──


def test_navigate_wrapper_preserves_payments_pwd_reauth_and_navigates_after_rl(monkeypatch):
    navigated: list[str] = []

    class _Page:
        def __init__(self, url: str):
            self.url = url

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [p])
    monkeypatch.setattr(
        payments_ops,
        "safe_navigate",
        lambda p, url, **kw: navigated.append(url) or setattr(p, "url", url) or True,
    )

    reauth_page = _Page(
        "https://accounts.google.com/v3/signin/challenge/pwd"
        "?TL=xyz&authuser=0&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue&rart=123"
    )
    au = payments_ops._navigate_payments_wrapper(reauth_page, payments_ops.PAYMENTS_SETTINGS_PATH)
    assert au == "0"
    assert navigated == []

    # 验证完成落到 /gp/w/rl?ruls=true 后，必须正常导航回 home/settings
    rl_page = _Page("https://payments.google.com/gp/w/rl?ruls=true")
    payments_ops._navigate_payments_wrapper(rl_page, payments_ops.PAYMENTS_SETTINGS_PATH, "0")
    assert len(navigated) == 1
    assert "/gp/w/u/0/home/settings" in navigated[0]


def test_settings_snapshot_resumes_from_pwd_reauth_without_wiping_context(monkeypatch):
    navigated: list[str] = []
    state = {
        "url": (
            "https://accounts.google.com/v3/signin/challenge/pwd"
            "?TL=abc&authuser=0&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Frl%3Fruls%3Dtrue&rart=999"
        ),
        "submitted": False,
    }

    class _FakeFrame:
        url = "https://payments.google.com/payments/u/0/embedded_settings?profile"

        def run_js(self, _script):
            return "PAYMENTS PROFILE ID 1303-0854-2431 COUNTRY/REGION United States (US)"

    class _Page:
        @property
        def url(self):
            return state["url"]

        def get_tabs(self):
            return []

        def get_frames(self):
            return []

    def fake_navigate(target_page, url, **kw):
        navigated.append(url)
        state["url"] = url
        return True

    def fake_enter_auth(target_page, pwd, totp, *, email=""):
        if not state["submitted"]:
            state["submitted"] = True
            state["url"] = "https://payments.google.com/gp/w/rl?ruls=true"
            return "password"
        return ""

    def fake_find_settings(target_page, *, timeout=20.0, cancel_token=None, stop_on_interrupt=False):
        if "/home/settings" in state["url"]:
            return _FakeFrame()
        return None

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(payments_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [p])
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda p: False)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present_with_context", fake_enter_auth)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", fake_find_settings)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda _s: None)

    snapshot, authuser = payments_ops._settings_snapshot_for(
        _Page(), "my-pass", "", email="user@gmail.com"
    )
    assert state["submitted"] is True
    assert authuser == "0"
    assert snapshot.country_code == "US"
    # 初始未冲掉密码页；仅在密码提交落到 /gp/w/rl 后导航了一次 home/settings
    assert len(navigated) == 1
    assert "/gp/w/u/0/home/settings" in navigated[0]


def test_change_payments_country_returns_captcha_required_and_resume_action(monkeypatch):
    class _RecaptchaPage:
        url = (
            "https://accounts.google.com/v3/signin/challenge/recaptcha"
            "?TL=secret&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Fhome%2Fsettings"
        )

        def get_tabs(self):
            return []

        def get_frames(self):
            return []

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [p])
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda p: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", lambda *a, **kw: None)
    monkeypatch.setattr(payments_ops, "_record_result", lambda *a, **kw: None)

    cfg = {
        "cardholder_name": "John Doe",
        "address_line1": "100 Main St",
        "city": "Newark",
        "state": "NJ",
        "postal_code": "07102",
        "card_number": "4242424242424242",
        "card_cvc": "123",
        "expiry_month": 12,
        "expiry_year": 2029,
    }
    res = payments_ops.change_payments_country_sync(_RecaptchaPage(), cfg, "pwd", email="a@gmail.com")
    assert res.success is False
    assert res.error_code == ErrorCode.CAPTCHA_REQUIRED
    assert res.extra["needs_manual"] is True
    assert res.extra["resume_action"] == "payments-country"
    assert res.extra["current_url"] == "https://accounts.google.com/v3/signin/challenge/recaptcha"
