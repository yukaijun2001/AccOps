"""登录后 Passkey「以后再说」自动跳过的测试。"""
from __future__ import annotations

import pytest

from services import browser


class _Surface:
    def __init__(self, label: str = "", page=None):
        self.label = label
        self.page = page

    def run_js(self, script: str):
        if "document.readyState" in script:
            return "complete"
        if "wanted.indexOf" in script:
            if self.page is not None and not self.page.logged_in:
                self.page.logged_in = True
                self.page.url = "https://myaccount.google.com/"
                self.page.html = "target@example.com"
                return self.label
            return ""
        return ""


class _PasskeyPage:
    def __init__(self, *, top_label: str = "", frame_label: str = ""):
        self.url = "https://accounts.google.com/speedbump/passkeyenrollment"
        self.html = ""
        self.logged_in = False
        self.top = _Surface(top_label, self)
        self.frame = _Surface(frame_label, self)

    @property
    def process_id(self) -> int:
        return 1

    def get_frames(self):
        return [self.frame]

    def run_js(self, script: str):
        return self.top.run_js(script)

    def ele(self, selector: str, timeout: float = 0):
        return None


@pytest.mark.parametrize(("top_label", "frame_label"), [
    ("以后再说", ""),
    ("", "Not now"),
])
def test_finish_login_challenges_clicks_skip_in_page_or_frame(
    monkeypatch,
    top_label,
    frame_label,
):
    page = _PasskeyPage(top_label=top_label, frame_label=frame_label)
    monkeypatch.setattr(browser, "wait_page_stable", lambda *args, **kwargs: True)
    monkeypatch.setattr(browser, "safe_ele", lambda *args, **kwargs: None)

    assert browser._finish_login_challenges(
        page,
        "target@example.com",
        timeout=2,
    ) is True
    assert page.logged_in is True
    assert page.url == "https://myaccount.google.com/"


def test_click_login_skip_script_returns_value():
    scripts: list[str] = []

    class _CapturePage:
        def get_frames(self):
            return []

        def run_js(self, script: str):
            scripts.append(script)
            return "Not now"

    assert browser._click_login_skip(_CapturePage()) == "Not now"
    assert len(scripts) == 1
    assert scripts[0].lstrip().startswith("return (function(labels)")
