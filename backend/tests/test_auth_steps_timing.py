"""认证输入时序、隐藏字段过滤、safe_click 失败感知与弹窗置顶单测。"""

from types import SimpleNamespace

from services import auth_steps, browser, page_wait


def test_safe_click_retries_and_falls_back_to_by_js_when_click_returns_false(monkeypatch):
    calls: list[bool] = []

    class _AnimatingEle:
        def click(self, by_js: bool = False):
            calls.append(by_js)
            if by_js:
                return self
            return False

    monkeypatch.setattr(page_wait.time, "sleep", lambda *a: None)
    assert page_wait.safe_click(_AnimatingEle(), retries=2, retry_delay=0) is True
    assert calls == [False, False, True]


def test_safe_click_returns_false_when_all_clicks_return_false(monkeypatch):
    class _BrokenEle:
        def click(self, by_js: bool = False):
            return False

    monkeypatch.setattr(page_wait.time, "sleep", lambda *a: None)
    assert page_wait.safe_click(_BrokenEle(), retries=2, retry_delay=0) is False


def test_enter_password_waits_for_visible_input_and_rejects_hidden_only(monkeypatch):
    """仅有隐藏 hiddenPassword 时 enter_password 不得继续输入或谎报成功。"""
    inputs: list[str] = []

    class _HiddenOnlyPage:
        def run_js(self, script: str):
            if "has_visible" in script:
                return {"ready": True, "has_any": True, "has_visible": False, "value_len": 0}
            return False

    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)
    monkeypatch.setattr(auth_steps, "safe_ele", lambda *a, **kw: inputs.append("ele") or object())

    assert auth_steps.enter_password(_HiddenOnlyPage(), "pw123", timeout=0) is False
    assert inputs == []


def test_enter_password_recovers_dropped_input_and_verifies_next_click(monkeypatch):
    """若首次 insertText 在弹窗动画期写空，自动重试/JS 兜底，且严格校验 Next 点击结果。"""
    events: list[str] = []
    state = {"probes": 0, "js_filled": False}

    class _PopupPage:
        def run_js(self, script: str):
            if "has_visible" in script:
                state["probes"] += 1
                # 第 1 次 _wait_for_visible_input -> 可见
                # 第 2、3 次 _fill_and_verify_input -> 模拟 insertText 被吞，value_len=0
                return {
                    "ready": True,
                    "has_any": True,
                    "has_visible": True,
                    "value_len": 5 if state["js_filled"] else 0,
                }
            if "HTMLInputElement.prototype" in script:
                state["js_filled"] = True
                events.append("js_fill_fallback")
                return True
            return False

    def fake_safe_ele(page, selector, timeout=0):
        if selector == auth_steps.SEL_PASSWORD_INPUT:
            return object()
        if "passwordNext" in selector:
            return object()
        return None

    monkeypatch.setattr(auth_steps, "safe_ele", fake_safe_ele)
    monkeypatch.setattr(auth_steps, "safe_input", lambda *a, **kw: events.append("safe_input") or True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: events.append("safe_click") or True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)

    assert auth_steps.enter_password(_PopupPage(), "pw123", timeout=2) is True
    assert events == ["safe_input", "safe_input", "js_fill_fallback", "safe_click"]


def test_enter_password_returns_false_when_input_or_next_click_fails(monkeypatch):
    monkeypatch.setattr(auth_steps, "safe_ele", lambda *a, **kw: object())
    monkeypatch.setattr(auth_steps, "safe_input", lambda *a, **kw: False)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)
    assert auth_steps.enter_password(object(), "pw123", timeout=1) is False

    monkeypatch.setattr(auth_steps, "safe_input", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: False)
    assert auth_steps.enter_password(object(), "pw123", timeout=1) is False


def test_enter_password_uses_valid_css_fallback_locator(monkeypatch):
    seen_selectors: list[str] = []

    def fake_safe_ele(page, selector, timeout=0):
        seen_selectors.append(selector)
        if selector.startswith('css:input[type="password"]'):
            return object()
        if selector == 'css:button[type="submit"]':
            return object()
        return None

    monkeypatch.setattr(auth_steps, "safe_ele", fake_safe_ele)
    monkeypatch.setattr(auth_steps, "safe_input", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)

    assert auth_steps.enter_password(object(), "pw123", timeout=1) is True
    assert any(
        s.startswith('css:input[type="password"]') and 'hiddenPassword' in s
        for s in seen_selectors
    )


def test_submit_totp_code_returns_false_when_next_click_fails(monkeypatch):
    monkeypatch.setattr(
        auth_steps,
        "safe_url",
        lambda page: "https://accounts.google.com/v3/signin/challenge/totp",
    )
    monkeypatch.setattr(auth_steps, "safe_ele", lambda *a, **kw: object())
    monkeypatch.setattr(auth_steps, "safe_input", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: False)
    monkeypatch.setattr(auth_steps.time, "time", lambda: 10.0)
    monkeypatch.setattr(auth_steps.time, "sleep", lambda *a: None)

    assert auth_steps.enter_totp(object(), "JBSWY3DPEHPK3PXP", timeout=1) is False


def test_enter_totp_replaces_residual_digits_instead_of_appending(monkeypatch):
    """Google 输入框残留旧验证码时，必须覆盖为单个 6 位码，不能拼接成 12/18 位。"""
    state = {"value": "111111", "expected": "654321", "js_filled": False}

    class _ResidualTotpPage:
        def run_js(self, script: str):
            if "has_visible" in script:
                return {
                    "ready": True,
                    "has_any": True,
                    "has_visible": True,
                    "value_len": len(state["value"]),
                    "value": state["value"],
                }
            if "HTMLInputElement.prototype" in script:
                state["value"] = state["expected"]
                state["js_filled"] = True
                return True
            return False

    def fake_safe_input(ele, value, **kwargs):
        # 模拟真实浏览器里 clear() 对 Google 自定义输入框无效，input() 追加到旧内容后
        state["value"] += value
        return True

    monkeypatch.setattr(auth_steps, "safe_url", lambda page: "https://accounts.google.com/v3/signin/challenge/totp")
    monkeypatch.setattr(auth_steps, "safe_ele", lambda *a, **kw: object())
    monkeypatch.setattr(auth_steps, "safe_input", fake_safe_input)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "sleep_active_cancel", lambda *a, **kw: None)
    monkeypatch.setattr(auth_steps, "claim_totp_code", lambda secret, **kw: "654321")

    assert auth_steps.enter_totp(_ResidualTotpPage(), "JBSWY3DPEHPK3PXP", timeout=1) is True
    assert state["js_filled"] is True
    assert state["value"] == "654321"


def test_focus_window_brings_accounts_popup_tab_to_front_last(monkeypatch):
    """存在 Google 重验证弹窗时，focus_window 必须将 accounts.google.com 弹窗最后置顶，防止主窗口盖住弹窗。"""
    order: list[str] = []

    class _Tab:
        def __init__(self, tab_id: str, url: str, label: str):
            self.tab_id = tab_id
            self.url = url
            self.label = label

        def run_cdp(self, cmd: str):
            order.append(f"{self.label}:{cmd}")

    popup_tab = _Tab("tab-popup", "https://accounts.google.com/v3/signin/challenge/pwd", "popup")
    main_page = _Tab("tab-main", "https://payments.google.com/gp/w/u/0/home/settings?hl=en", "main")
    main_page.get_tabs = lambda: [main_page, popup_tab]

    mgr = browser.BrowserManager()
    mgr._instances[18] = SimpleNamespace(
        profile_id=18,
        page=main_page,
        pid=None,
        state="idle",
        last_active_at=0.0,
    )
    monkeypatch.setattr(mgr, "is_running", lambda pid: pid == 18)
    monkeypatch.setattr(mgr, "_instance_pid", lambda inst: None)

    assert mgr.focus_window(18) is True
    assert order == ["main:Page.bringToFront", "popup:Page.bringToFront"]


def test_focus_keeper_only_raises_existing_auth_popup(monkeypatch):
    """周期复核时不先切回主窗口，避免人工验证弹窗每半秒闪烁一次。"""
    order: list[str] = []

    class _Tab:
        def __init__(self, tab_id: str, url: str, label: str):
            self.tab_id = tab_id
            self.url = url
            self.label = label

        def run_cdp(self, cmd: str):
            order.append(f"{self.label}:{cmd}")

    popup_tab = _Tab("tab-popup", "https://accounts.google.com/v3/signin/challenge/pwd", "popup")
    main_page = _Tab("tab-main", "https://payments.google.com", "main")
    main_page.get_tabs = lambda: [main_page, popup_tab]

    mgr = browser.BrowserManager()
    mgr._instances[18] = SimpleNamespace(
        profile_id=18,
        page=main_page,
        pid=None,
        state="idle",
        last_active_at=0.0,
    )
    monkeypatch.setattr(mgr, "is_running", lambda pid: pid == 18)
    monkeypatch.setattr(mgr, "_instance_pid", lambda inst: None)

    assert mgr.focus_window(18, only_if_needed=True) is True
    assert order == ["popup:Page.bringToFront"]
