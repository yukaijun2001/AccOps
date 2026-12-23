"""Google accountchooser 自动登录回归测试。"""
from __future__ import annotations

from core.constants import SEL_EMAIL_INPUT, SEL_EMAIL_NEXT, SEL_PASSWORD_INPUT
from services import browser
from services.browser import LoginOutcome

_ACCOUNT_CHOOSER_URL = (
    "https://accounts.google.com/v3/signin/accountchooser"
    "?authuser=0"
    "&continue=https://myaccount.google.com/signinoptions/password%3Fhl%3Den"
    "&flowName=GlifWebSignIn&flowEntry=ServiceLogin"
)
_IDENTIFIER_URL = "https://accounts.google.com/v3/signin/identifier?flowName=GlifWebSignIn"
_PASSWORD_URL = "https://accounts.google.com/v3/signin/challenge/pwd?TL=test"


class _Element:
    pass


class _Page:
    def __init__(self, *, url: str):
        self.url = url
        self.html = ""
        self.text = ""
        self.password_visible = False
        self.email_visible = False
        self.email_next_visible = False

    def ele(self, selector: str, timeout: float = 0):
        if self.password_visible and selector in {
            SEL_PASSWORD_INPUT,
            'input[type="password"]',
        }:
            return _Element()
        if self.email_visible and selector == SEL_EMAIL_INPUT:
            return _Element()
        if self.email_next_visible and selector == SEL_EMAIL_NEXT:
            return _Element()
        return None

    def run_js(self, script: str):
        if "innerText" in script:
            return self.text
        if "document.readyState" in script:
            return "complete"
        return ""

    def get_frames(self):
        return []


def _assert_password_login_finishes(monkeypatch, page, *, action: str):
    chooser_calls: list[bool] = []
    passwords: list[str] = []
    navigated: list[str] = []

    def fake_chooser(p, email, *, switch_only=False):
        chooser_calls.append(switch_only)
        if action == "selected":
            p.url = _PASSWORD_URL
            p.html = f"<div>{email}</div><input type='password'>"
            p.password_visible = True
        else:
            p.url = _IDENTIFIER_URL
            p.email_visible = True
            p.email_next_visible = True
        return action

    def fake_navigate(p, url, **kwargs):
        navigated.append(url)
        return True

    def fake_finish(*args, **kwargs):
        return LoginOutcome(success=True, reason="ok", url="https://myaccount.google.com/")

    monkeypatch.setattr(browser, "_select_or_switch_account_on_chooser", fake_chooser)
    monkeypatch.setattr(browser, "safe_navigate", fake_navigate)
    monkeypatch.setattr(browser, "_finish_login_with_diagnosis", fake_finish)
    monkeypatch.setattr(browser.time, "sleep", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        browser,
        "enter_password",
        lambda p, password, timeout=10: passwords.append(password) or True,
    )

    return chooser_calls, passwords, navigated


def test_login_selects_signed_out_target_account_and_enters_password(monkeypatch):
    page = _Page(url=_ACCOUNT_CHOOSER_URL)
    page.html = "<div data-identifier='testuser@gmail.com'>Signed out</div>"
    page.text = "Choose an account\ntestuser@gmail.com\nSigned out"
    chooser_calls, passwords, navigated = _assert_password_login_finishes(
        monkeypatch,
        page,
        action="selected",
    )

    outcome = browser.login_with_detail(
        page,
        "test.user@gmail.com",
        "CurrentPassword1",
    )

    assert outcome.success is True
    assert chooser_calls == [False]
    assert passwords == ["CurrentPassword1"]
    assert navigated == []


def test_login_uses_another_account_then_submits_email(monkeypatch):
    page = _Page(url=_ACCOUNT_CHOOSER_URL)
    page.html = "<div role='link'>Use another account</div>"
    page.text = "Choose an account\nUse another account"
    chooser_calls, passwords, navigated = _assert_password_login_finishes(
        monkeypatch,
        page,
        action="use_another",
    )

    submitted_emails: list[str] = []
    next_clicks: list[bool] = []
    monkeypatch.setattr(
        browser,
        "safe_input",
        lambda element, value, page=None: submitted_emails.append(value) or True,
    )
    monkeypatch.setattr(
        browser,
        "safe_click",
        lambda element, page=None: next_clicks.append(True) or True,
    )
    monkeypatch.setattr(
        browser,
        "_wait_for_password_or_blocker",
        lambda *args, **kwargs: ("password", None),
    )

    outcome = browser.login_with_detail(
        page,
        "test.user@gmail.com",
        "CurrentPassword1",
    )

    assert outcome.success is True
    assert chooser_calls == [False]
    assert submitted_emails == ["test.user@gmail.com"]
    assert next_clicks == [True]
    assert passwords == ["CurrentPassword1"]
    assert navigated == []
