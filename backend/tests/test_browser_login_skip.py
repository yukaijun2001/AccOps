"""登录后 Passkey「以后再说」自动跳过的测试。"""
from __future__ import annotations

import json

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
    assert '[jsname="LgbsSe"]' in scripts[0]
    assert ".VfPpkd-LgbsSe" in scripts[0]
    assert '[jsaction*="click:"]' in scripts[0]
    assert "mousedown" in scripts[0]


def test_account_chooser_selector_matches_saved_identity_and_multilingual_switch():
    scripts: list[str] = []

    class _CapturePage:
        def get_frames(self):
            return []

        def run_js(self, script: str):
            scripts.append(script)
            return "selected"

    page = _CapturePage()
    action = browser._select_or_switch_account_on_chooser(
        page,
        "Test.User@gmail.com",
    )

    assert action == "selected"
    assert '[data-identifier]' in scripts[0]
    assert "testuser@gmail.com" in scripts[0]
    assert "Use another account" in scripts[0]
    assert "使用其他账号" in scripts[0]
    assert "__ACC_" not in scripts[0]
    assert ", false)" in scripts[0]

    assert browser._select_or_switch_account_on_chooser(
        page,
        "Test.User@gmail.com",
        switch_only=True,
    ) == "selected"
    assert ", true)" in scripts[1]


def test_login_skip_labels_cover_major_languages():
    """跳过按钮文案需覆盖各国语言（重点：越南语 Để sau，曾是线上失败的直接原因）。"""
    wanted = {value.strip().lower() for value in browser._LOGIN_SKIP_LABELS}
    for label in (
        "Để sau",          # vi
        "Not now",         # en
        "以后再说",         # zh-CN
        "以後再說",         # zh-TW
        "後で",             # ja
        "나중에",           # ko
        "Nanti saja",      # id
        "Şimdi değil",     # tr
        "Не сейчас",       # ru
        "Nicht jetzt",     # de
        "Pas maintenant",  # fr
        "Ahora no",        # es
        "Agora não",       # pt
        "Non ora",         # it
        "ليس الآن",        # ar
        "לא עכשיו",        # he
        "ไม่ใช่ตอนนี้",      # th
        "अभी नहीं",         # hi
    ):
        assert label.lower() in wanted, label


def test_structural_skip_fallback_only_for_myaccount_interstitials():
    assert browser._is_google_skip_structural_url(
        "https://myaccount.google.com/verification/selfie/precollection?hl=en"
    ) is True
    assert browser._is_google_skip_structural_url(
        "https://myaccount.google.com/interstitials/foo"
    ) is True
    assert browser._is_google_skip_structural_url(
        "https://accounts.google.com/v3/signin/challenge/totp"
    ) is False
    assert browser._is_google_skip_structural_url("https://myaccount.google.com/") is False


def test_click_login_skip_uses_real_cdp_mouse_click_when_coords_returned():
    """Google Wiz 按钮忽略 JS 合成 click：拿到坐标后必须走 CDP 真实鼠标事件。"""
    cdp_calls = []
    scripts: list[str] = []

    class _SelfiePage:
        url = "https://myaccount.google.com/verification/selfie/precollection?hl=en"

        def get_frames(self):
            return []

        def run_js(self, script: str):
            scripts.append(script)
            return json.dumps({"text": "Để sau", "x": 1030.5, "y": 573.5})

        def run_cdp(self, cmd, **kwargs):
            cdp_calls.append((cmd, kwargs))
            return {}

    page = _SelfiePage()
    assert browser._click_login_skip(page) == "Để sau"

    assert [c[0] for c in cdp_calls] == ["Input.dispatchMouseEvent"] * 3
    assert [c[1]["type"] for c in cdp_calls] == ["mouseMoved", "mousePressed", "mouseReleased"]
    assert cdp_calls[1][1]["x"] == 1030.5
    assert cdp_calls[1][1]["y"] == 573.5
    assert cdp_calls[1][1]["button"] == "left"
    # 只用可信脚本跑一次，不应再触发 JS 合成点击脚本
    assert len(scripts) == 1
    assert "var trustedClick = true;" in scripts[0]
    assert "var allowStructural = true;" in scripts[0]
    assert "__ACC_" not in scripts[0]


def test_click_login_skip_falls_back_to_js_click_without_cdp():
    scripts: list[str] = []

    class _NoCdpPage:
        url = "https://accounts.google.com/speedbump/passkeyenrollment"

        def get_frames(self):
            return []

        def run_js(self, script: str):
            scripts.append(script)
            if "var trustedClick = true;" in script:
                return json.dumps({"text": "以后再说", "x": 10.0, "y": 20.0})
            return json.dumps({"text": "以后再说", "x": None, "y": None})

    page = _NoCdpPage()
    assert browser._click_login_skip(page) == "以后再说"
    assert len(scripts) == 2
    assert "var trustedClick = true;" in scripts[0]
    assert "var allowStructural = false;" in scripts[0]
    assert "var trustedClick = false;" in scripts[1]


def test_click_login_skip_structural_script_markers():
    """结构兜底必须限定在底部操作栏里，并排除 Material 主按钮。"""
    scripts: list[str] = []

    class _Page:
        url = "https://myaccount.google.com/verification/selfie/precollection?hl=vi"

        def get_frames(self):
            return []

        def run_js(self, script: str):
            scripts.append(script)
            return json.dumps({"text": "Để sau", "x": 1.0, "y": 2.0})

        def run_cdp(self, cmd, **kwargs):
            return {}

    browser._click_login_skip(_Page())
    script = scripts[0]
    assert 'div[jsname="DH6Rkf"]' in script
    assert "k8QpJ" in script and "nCP5yc" in script
    assert "var allowStructural = true;" in script
