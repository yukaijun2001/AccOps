"""登录完成判定的轮询测试。"""

from __future__ import annotations

from dataclasses import dataclass

from services.browser import _wait_for_login_success


@dataclass
class _LoginState:
    url: str
    html: str


class _FakePage:
    """按每次快照推进状态的最小 DrissionPage 替身。"""

    def __init__(self, states: list[_LoginState], avatar: bool = False):
        self._states = states
        self._index = 0
        self._avatar = avatar

    @property
    def _current(self) -> _LoginState:
        return self._states[min(self._index, len(self._states) - 1)]

    @property
    def url(self) -> str:
        return self._current.url

    @property
    def html(self) -> str:
        html = self._current.html
        if self._index < len(self._states) - 1:
            self._index += 1
        return html

    def ele(self, selector: str, timeout: float = 0):
        if self._avatar and selector in {"@aria-label=Google Account", "img.gb_q"}:
            return object()
        return None


def test_login_success_waits_for_delayed_google_redirect():
    page = _FakePage([
        _LoginState(
            "https://accounts.google.com/v3/signin/challenge/pwd",
            "Enter your password",
        ),
        _LoginState(
            "https://myaccount.google.com/?utm_source=sign_in_no_continue",
            "<meta property='og-profile-acct' content='target@example.com'>",
        ),
    ])

    assert _wait_for_login_success(
        page, "target@example.com", timeout=0.2, poll_interval=0.01
    ) is True


def test_login_success_rejects_wrong_account_identity():
    page = _FakePage([
        _LoginState(
            "https://myaccount.google.com/?utm_source=sign_in_no_continue",
            "<meta property='og-profile-acct' content='other@example.com'>",
        ),
    ])

    assert _wait_for_login_success(page, "target@example.com", timeout=0) is False


def test_login_success_matches_gmail_without_dots():
    page = _FakePage([
        _LoginState(
            "https://myaccount.google.com/",
            "<meta content='alicesmith@gmail.com'>",
        ),
    ])

    assert _wait_for_login_success(
        page, "Alice.Smith@gmail.com", timeout=0
    ) is True


def test_login_success_does_not_accept_rotate_cookies_page():
    page = _FakePage([
        _LoginState(
            "https://accounts.google.com/RotateCookiesPage",
            "target@example.com",
        ),
    ])

    assert _wait_for_login_success(page, "target@example.com", timeout=0) is False


def test_login_success_uses_avatar_fallback_after_timeout():
    page = _FakePage([
        _LoginState(
            "https://accounts.google.com/RotateCookiesPage",
            "",
        ),
    ], avatar=True)

    assert _wait_for_login_success(page, "target@example.com", timeout=0) is True
