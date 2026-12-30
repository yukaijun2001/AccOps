import json
from types import SimpleNamespace
from urllib.parse import parse_qsl, urlencode

import pytest

from services.automation.core import payments_ops
from services.payments_api import (
    CapturedRequest,
    PaymentsFrameState,
    PaymentsProtocolError,
    PaymentsSettingsSnapshot,
    SaveInstrumentResult,
    build_instrument_payload,
)

CONFIG = {
    "country": "US",
    "cardholder_name": "Test Cardholder",
    "address_line1": "1 Main Street",
    "address_line2": "",
    "city": "Jersey City",
    "state": "NJ",
    "postal_code": "07310",
    "card_number": "4242424242424242",
    "card_cvc": "123",
    "expiry_month": 11,
    "expiry_year": 2029,
}


def _dynamic_instrument_body(config: dict | None = None) -> str:
    """模拟 Payments iframe 生成的动态令牌 + 完整绑卡请求体。"""
    state = PaymentsFrameState(
        response_context=[182, "dynamic-context"],
        xsrf="dynamic-xsrf",
        data_tokens={"creditCardForm-1": "dynamic-secure-field"},
        session_data="dynamic-session",
    )
    fields = build_instrument_payload(
        state,
        CONFIG if config is None else config,
        widget_token="!dynamic-botguard-token",
        telemetry="dynamic-telemetry",
    )
    return urlencode(fields)


class _FakeSettingsFrame:
    def __init__(self, url: str, text: str):
        self.url = url
        self.text = text

    def run_js(self, script: str):
        assert "document.body.innerText" in script
        return self.text


def test_auth_continue_clicks_verify_its_you(monkeypatch):
    clicks = []

    class _VerifySurface:
        def run_js(self, script: str):
            if "document.body.innerText" in script:
                return "Verify to see payments info\nVerify it's you"
            if "nodes.length" in script and "verify it's you" in script:
                clicks.append("verify")
                return True
            return False

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [_VerifySurface()])

    assert payments_ops._click_auth_continue(object()) is True
    assert clicks == ["verify"]


def test_ensure_us_country_opens_dropdown_and_selects_us(monkeypatch):
    clicked = {"selector": 0, "menu": 0}

    class _Selector:
        def click(self):
            clicked["selector"] += 1

    class _CountryFrame:
        selected = False

        def ele(self, selector: str, timeout: float = 0):
            assert selector == "css:.countryselector-select"
            return _Selector()

        def run_js(self, script: str):
            if self.selected:
                return {"value": "US", "caption": "United States (US)"}
            return {"value": "IE", "caption": "Ireland (IE)"}

    frame = _CountryFrame()

    def choose(page, target_frame, label):
        clicked["menu"] += 1
        assert label == "United States (US)"
        target_frame.selected = True
        return True

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *args, **kwargs: frame)
    monkeypatch.setattr(payments_ops, "_select_visible_menu_option", choose)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args: None)

    result = payments_ops._ensure_us_country(object(), frame)

    assert result is frame
    assert clicked == {"selector": 1, "menu": 1}


def test_select_visible_menu_option_matches_exact_label(monkeypatch):
    selected = []

    class _Option:
        def __init__(self, text):
            self.text = text

        def click(self):
            selected.append(self.text)

    class _Frame:
        def eles(self, selector: str):
            assert "menuitem" in selector
            return [_Option("United States Minor Outlying Islands"), _Option("United States (US)")]

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *args, **kwargs: _Frame())

    assert payments_ops._select_visible_menu_option(
        object(), _Frame(), "United States (US)"
    ) is True
    assert selected == ["United States (US)"]


def test_settings_snapshot_accepts_signup_as_no_profile(monkeypatch):
    class _SignupPage:
        url = "https://payments.google.com/gp/w/home/signup?sctid=123"

        def run_js(self, script: str):
            return "Add a payment method"

    signup = _SignupPage()
    monkeypatch.setattr(
        payments_ops,
        "_navigate_payments_wrapper",
        lambda *args, **kwargs: "",
    )
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])

    snapshot, authuser = payments_ops._settings_snapshot_for(
        signup,
        "password",
        "",
    )

    assert authuser == ""
    assert snapshot.has_profile is False
    assert snapshot.raw_text == "No payments profile"


def test_navigation_returns_to_settings_after_resolving_authuser(monkeypatch):
    navigations = []

    class _Page:
        url = "https://accounts.google.com/ServiceLogin"

    page = _Page()

    def navigate(target_page, url, **kwargs):
        navigations.append(url)
        if "/payments/home" in url:
            target_page.url = "https://payments.google.com/payments/u/3/home"
        return True

    monkeypatch.setattr(payments_ops, "safe_navigate", navigate)
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda surface: [surface])

    authuser = payments_ops._navigate_payments_wrapper(
        page,
        payments_ops.PAYMENTS_SETTINGS_PATH,
    )

    assert authuser == "3"
    assert navigations == [
        "https://payments.google.com/gp/w/home/settings?hl=en",
        "https://payments.google.com/payments/home?hl=en",
        "https://payments.google.com/gp/w/u/3/home/settings?hl=en",
    ]


def test_settings_snapshot_skips_general_iframe(monkeypatch):
    general = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/3/embedded_settings?general",
        "General settings Language English",
    )
    payments = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/3/embedded_settings?profile",
        "PAYMENTS PROFILE ID 7343-3662-7548 COUNTRY/REGION United States (US)",
    )
    monkeypatch.setattr(
        payments_ops,
        "_navigate_payments_wrapper",
        lambda *args, **kwargs: "3",
    )
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [general, payments])

    snapshot, authuser = payments_ops._settings_snapshot_for(
        object(),
        "password",
        "",
    )

    assert authuser == "3"
    assert snapshot.country_code == "US"
    assert snapshot.profile_id == "7343-3662-7548"


def test_settings_snapshot_returns_after_reauth(monkeypatch):
    payments = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/3/embedded_settings?profile",
        "PAYMENTS PROFILE ID 7343-3662-7548 COUNTRY/REGION United States (US)",
    )
    nav_calls = []
    find_calls = 0

    def navigate(*args, **kwargs):
        nav_calls.append(args[1])
        return "" if len(nav_calls) == 1 else "3"

    def find_frame(*args, **kwargs):
        nonlocal find_calls
        find_calls += 1
        if len(nav_calls) >= 2 and find_calls >= 3:
            return payments
        return None

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", navigate)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", find_frame)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *args, **kwargs: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        payments_ops,
        "_enter_auth_if_present",
        lambda *args, **kwargs: "totp",
    )
    monkeypatch.setattr(
        payments_ops,
        "safe_url",
        lambda surface: "https://payments.google.com/gp/w/home/activity",
    )

    snapshot, authuser = payments_ops._settings_snapshot_for(
        object(),
        "password",
        "totp-secret",
    )

    assert authuser == "3"
    assert nav_calls[1] == payments_ops.PAYMENTS_SETTINGS_PATH
    assert snapshot.country_code == "US"
    assert snapshot.profile_id == "7343-3662-7548"


def test_change_country_is_noop_when_already_target(monkeypatch):
    calls = []
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (
            PaymentsSettingsSnapshot(
                country_code="US",
                country_name="United States",
                profile_id="1234-5678-9012",
                raw_text="1 Main Street Jersey City 07310",
            ),
            "3",
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: calls.append("close"),
    )
    result = payments_ops.change_payments_country_sync(
        object(),
        CONFIG,
        "password",
        target_country="US",
    )

    assert result.success is True
    assert result.extra["noop"] is True
    assert result.extra["country"] == "US"
    assert result.extra["payments_profile_id"] == "1234-5678-9012"
    assert calls == []


def test_issuer_decline_still_succeeds_when_settings_is_us(monkeypatch):
    snapshots = iter([
        (
            PaymentsSettingsSnapshot(
                country_code="TH",
                country_name="Thailand",
                profile_id="1111-2222-3333",
                raw_text="Thailand",
            ),
            "3",
        ),
        (
            PaymentsSettingsSnapshot(
                country_code="US",
                country_name="United States",
                profile_id="4444-5555-6666",
                raw_text="1 Main Street Jersey City 07310 United States",
            ),
            "3",
        ),
    ])
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: next(snapshots),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: ("3", 200),
    )
    monkeypatch.setattr(
        payments_ops,
        "_save_credit_card",
        lambda *args, **kwargs: (
            SaveInstrumentResult(
                accepted=False,
                payment_method_rejected=True,
                provider_error_code="OR-CCSEH-25",
                message="issuer declined",
            ),
            "3",
            True,
        ),
    )

    result = payments_ops.change_payments_country_sync(
        object(),
        CONFIG,
        "password",
        target_country="US",
    )

    assert result.success is True
    assert result.extra["previous_country"] == "TH"
    assert result.extra["country"] == "US"
    assert result.extra["payments_profile_id"] == "4444-5555-6666"
    assert result.extra["payment_method_rejected"] is True
    assert result.extra["provider_error_code"] == "OR-CCSEH-25"
    assert result.extra["address_verified"] is True
    assert "发卡行拒绝绑卡" in result.message


def test_expand_billing_address_uses_real_click_and_verifies_visible(monkeypatch):
    state = {"expanded": False, "clicks": []}

    class _Trigger:
        def click(self):
            state["clicks"].append("trigger")
            state["expanded"] = True

    class _Frame:
        def ele(self, selector: str, timeout: float = 0):
            if selector == "css:.b3-collapsing-form-collapsed-content":
                return _Trigger()
            return None

        def run_js(self, script: str):
            if "ADDRESS_LINE_1" in script:
                return state["expanded"]
            if ".countryselector-select" in script:
                return state["expanded"]
            return False

    frame = _Frame()
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *args, **kwargs: frame)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args: None)

    result = payments_ops._expand_billing_address(object(), frame, require_address_fields=True)

    assert result is frame
    assert state["clicks"] == ["trigger"]
    assert state["expanded"] is True


def test_fill_instrument_form_selects_country_and_address_before_card(monkeypatch):
    steps = []
    frame = object()

    def fake_expand(page, target_frame, *, require_address_fields=False):
        steps.append(("expand", require_address_fields))
        return target_frame

    def fake_country(page, target_frame):
        steps.append(("country", "US"))
        return target_frame

    def fake_fill(target_frame, values):
        steps.append(("fill", sorted(values.keys())))
        return {k: True for k in values}

    def fake_select(page, target_frame, data_name, value, label):
        steps.append(("select", data_name, value, label))
        return target_frame

    monkeypatch.setattr(payments_ops, "_expand_billing_address", fake_expand)
    monkeypatch.setattr(payments_ops, "_ensure_us_country", fake_country)
    monkeypatch.setattr(payments_ops, "_fill_inputs_js", fake_fill)
    monkeypatch.setattr(payments_ops, "_select_address_option", fake_select)
    monkeypatch.setattr(
        payments_ops,
        "_country_selection",
        lambda target_frame: ("US", "United States (US)"),
    )
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args: None)

    _, report = payments_ops._fill_instrument_form(object(), frame, CONFIG)

    assert steps == [
        ("expand", False),
        ("country", "US"),
        ("expand", True),
        ("select", "ADMIN_AREA", "NJ", "New Jersey"),
        ("fill", ["ADDRESS_LINE_1", "ADDRESS_LINE_2", "LOCALITY", "POSTAL_CODE"]),
        ("fill", ["cardnumber", "ccmonth", "ccname", "ccyear", "cvc"]),
    ]
    assert report["ADDRESS_LINE_1"] is True
    assert report["cardnumber"] is True


def test_ensure_us_country_waits_for_iframe_reload_after_switch(monkeypatch):
    """切换国家后旧 iframe 会先短暂显示 US，约 3~4 秒后整个 iframe 重载并重新折叠。"""
    state = {
        "polls_after_us": 0,
        "selected": False,
        "reloaded": False,
        "marker": None,
    }

    class _Selector:
        def click(self):
            pass

    class _Frame:
        def ele(self, selector: str, timeout: float = 0):
            assert selector == "css:.countryselector-select"
            return _Selector()

        def run_js(self, script: str):
            if "window.__accopsCountrySwitchToken =" in script:
                state["marker"] = "planted"
                return True
            if "cleared: window.__accopsCountrySwitchToken" in script:
                state["polls_after_us"] += 1
                if state["polls_after_us"] >= 3:
                    state["reloaded"] = True
                    state["marker"] = None
                return {"cleared": state["reloaded"], "ready": state["reloaded"]}
            if "classList.contains('collapsed')" in script:
                return True
            if "countryselector-select" in script and "COUNTRY" in script:
                if state["selected"]:
                    return {"value": "US", "caption": "United States (US)"}
                return {"value": "SA", "caption": "Saudi Arabia (SA)"}
            return True

    frame = _Frame()

    def choose(page, target_frame, label):
        assert label == "United States (US)"
        state["selected"] = True
        return True

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *args, **kwargs: frame)
    monkeypatch.setattr(payments_ops, "_select_visible_menu_option", choose)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args: None)

    result = payments_ops._ensure_us_country(object(), frame)

    assert result is frame
    assert state["reloaded"] is True
    assert state["polls_after_us"] == 3


def test_select_address_option_reexpands_and_retries_after_no_rect_error(monkeypatch):
    state = {"expanded": False, "clicks": 0, "reexpands": 0}

    class _FakeNoRectError(Exception):
        pass

    class _Selector:
        def click(self):
            state["clicks"] += 1
            if state["clicks"] == 1:
                # 模拟点击瞬间页面重新折叠触发 DrissionPage NoRectError
                state["expanded"] = False
                raise _FakeNoRectError("This element has no location or size.")

    class _Frame:
        def ele(self, selector: str, timeout: float = 0):
            if 'ADMIN_AREA' in selector:
                return _Selector()
            return None

        def run_js(self, script: str):
            if "classList.contains('collapsed')" in script:
                return state["expanded"]
            if "el.textContent" in script:
                return "New Jersey"
            return None

    frame = _Frame()

    def fake_expand(page, target_frame, *, require_address_fields=False):
        assert require_address_fields is True
        state["reexpands"] += 1
        state["expanded"] = True
        return target_frame

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *args, **kwargs: frame)
    monkeypatch.setattr(payments_ops, "_expand_billing_address", fake_expand)
    monkeypatch.setattr(
        payments_ops,
        "_select_visible_menu_option",
        lambda page, target_frame, label: label == "New Jersey",
    )
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args: None)

    result = payments_ops._select_address_option(
        object(), frame, "ADMIN_AREA", "NJ", "New Jersey"
    )

    assert result is frame
    assert state["clicks"] == 2
    assert state["reexpands"] == 2


def test_fill_inputs_js_dispatches_keyboard_and_input_events():
    captured_scripts = []

    class _Frame:
        def run_js(self, script: str):
            captured_scripts.append(script)
            return {"cardnumber": True}

    report = payments_ops._fill_inputs_js(_Frame(), {"cardnumber": "4242424242424242"})

    assert report == {"cardnumber": True}
    assert len(captured_scripts) == 1
    assert "KeyboardEvent('keydown'" in captured_scripts[0]
    assert "KeyboardEvent('keyup'" in captured_scripts[0]
    assert "Event('input'" in captured_scripts[0]
    assert "Event('change'" in captured_scripts[0]


def test_xhr_capture_hook_returns_value_and_hooks_xhr_and_fetch():
    hook = payments_ops._XHR_CAPTURE_HOOK.lstrip()
    assert hook.startswith("return (function(")
    assert "XMLHttpRequest.prototype.send" in hook
    assert "window.fetch" in hook


def test_click_text_returns_top_level_and_prefers_real_ele_click():
    calls = []

    class _Btn:
        def click(self):
            calls.append("real_click")

    class _Surface:
        def run_js(self, script: str):
            assert script.lstrip().startswith("return (function(")
            calls.append("run_js")
            return True

        def ele(self, selector: str, timeout: float = 0):
            assert selector == 'css:[data-accops-click-target="1"]'
            return _Btn()

    assert payments_ops._click_text(_Surface(), "Save", contains=False) is True
    assert calls == ["run_js", "real_click"]


def test_click_save_button_uses_real_click_and_detects_disabled():
    clicked = []

    class _Btn:
        def click(self):
            clicked.append("real_save")

    class _EnabledFrame:
        def run_js(self, script: str):
            assert script.lstrip().startswith("return (function(")
            return {"status": "ready", "text": "Save"}

        def ele(self, selector: str, timeout: float = 0):
            assert selector == 'css:[data-accops-save-target="1"]'
            return _Btn()

    class _DisabledFrame:
        def run_js(self, script: str):
            return {"status": "disabled", "text": "Save"}

        def ele(self, selector: str, timeout: float = 0):
            raise AssertionError("disabled button must not be clicked")

    assert payments_ops._click_save_button(_EnabledFrame()) == ("clicked", "Save")
    assert clicked == ["real_save"]
    assert payments_ops._click_save_button(_DisabledFrame()) == ("disabled", "Save")


def test_parse_visible_save_decline_avoids_heading_false_positive():
    assert (
        payments_ops._parse_visible_save_decline(
            "Add a payment method Enjoy fast and secure payments"
        )
        is None
    )
    parsed = payments_ops._parse_visible_save_decline(
        "Your card's issuer declined this request. [OR-CCSEH-25]"
    )
    assert parsed is not None
    assert parsed.payment_method_rejected is True
    assert parsed.provider_error_code == "OR-CCSEH-25"


def test_save_credit_card_repairs_invalid_inputs_and_replays_capture(monkeypatch):
    state = {"attempt": 0, "repaired": False, "replayed": False}

    class _FakeResp:
        text = ")]}'\n[null,null,[\"Your card's issuer declined this request. [OR-CCSEH-25]\",1]]"

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def replay(self, captured, *, referer=""):
            state["replayed"] = True
            assert captured.url.endswith("/instrument_manager_save_page")
            return _FakeResp()

    frame = object()
    monkeypatch.setattr(payments_ops, "_open_instrument_manager", lambda *a, **kw: (frame, "0"))
    monkeypatch.setattr(payments_ops, "_fill_instrument_form", lambda *a, **kw: (frame, {}))
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(payments_ops, "_activate_xhr_capture", lambda *a, **kw: True)
    monkeypatch.setattr(payments_ops, "safe_url", lambda *a: "https://payments.google.com/embedded/instrument_manager")
    monkeypatch.setattr(payments_ops, "_payments_api", lambda *a: _FakeAPI())
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 1.5
        return clock["t"]

    monkeypatch.setattr(payments_ops.time, "monotonic", fake_monotonic)

    def fake_click_save(target_frame):
        state["attempt"] += 1
        return ("clicked", "Save")

    def fake_read_capture(target_frame):
        if state["attempt"] >= 2:
            return CapturedRequest(
                url="https://payments.google.com/payments/u/0/embedded/instrument_manager_save_page",
                body=_dynamic_instrument_body(),
            )
        return None

    def fake_errors(target_frame):
        return ["Invalid card number"] if state["attempt"] == 1 else []

    def fake_repair(target_frame, expected):
        state["repaired"] = True
        return ["cardnumber"]

    monkeypatch.setattr(payments_ops, "_click_save_button", fake_click_save)
    monkeypatch.setattr(payments_ops, "_read_capture", fake_read_capture)
    monkeypatch.setattr(payments_ops, "_collect_form_errors", fake_errors)
    monkeypatch.setattr(payments_ops, "_repair_invalid_inputs", fake_repair)

    result, authuser, replayed = payments_ops._save_credit_card(
        object(), CONFIG, authuser="0", password="pwd", totp_secret=""
    )

    assert state["repaired"] is True
    assert state["replayed"] is True
    assert replayed is True
    assert authuser == "0"
    assert result.payment_method_rejected is True
    assert result.provider_error_code == "OR-CCSEH-25"


def test_save_credit_card_raises_when_save_never_triggers_request(monkeypatch):
    frame = object()
    click_calls = {"count": 0}
    capture_block_calls: list[bool] = []

    def fake_click_save(*args, **kwargs):
        click_calls["count"] += 1
        return ("clicked", "Save")

    monkeypatch.setattr(payments_ops, "_open_instrument_manager", lambda *a, **kw: (frame, "0"))
    monkeypatch.setattr(payments_ops, "_fill_instrument_form", lambda *a, **kw: (frame, {}))
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(payments_ops, "_activate_xhr_capture", lambda *a, **kw: True)
    monkeypatch.setattr(
        payments_ops,
        "_set_capture_block",
        lambda frame, block: capture_block_calls.append(block),
    )
    monkeypatch.setattr(payments_ops, "_click_save_button", fake_click_save)
    monkeypatch.setattr(payments_ops, "_read_capture", lambda *a, **kw: None)
    monkeypatch.setattr(payments_ops, "_collect_form_errors", lambda *a, **kw: [])
    monkeypatch.setattr(payments_ops, "_visible_text", lambda *a, **kw: "Add credit or debit card")
    monkeypatch.setattr(payments_ops, "_read_seen_requests", lambda *a, **kw: [])
    monkeypatch.setattr(payments_ops, "safe_url", lambda *a: "https://payments.google.com/embedded/instrument_manager")
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    clock = {"t": 0.0}

    def fake_monotonic():
        clock["t"] += 10.0
        return clock["t"]

    monkeypatch.setattr(payments_ops.time, "monotonic", fake_monotonic)

    with pytest.raises(PaymentsProtocolError, match="未触发付款保存请求"):
        payments_ops._save_credit_card(
            object(), CONFIG, authuser="0", password="pwd", totp_secret=""
        )

    assert click_calls["count"] == 1
    assert capture_block_calls[-1] is False


def test_settings_snapshot_fast_fails_when_account_is_signed_out(monkeypatch):
    class _SignedOutPage:
        url = "https://accounts.google.com/v3/signin/accountchooser?continue=https://payments.google.com"

        def run_js(self, script: str):
            return "Choose an account\nuser@gmail.com\nSigned out"

    page = _SignedOutPage()
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "")
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", lambda *a, **kw: None)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present", lambda *a, **kw: "")
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    with pytest.raises(PaymentsProtocolError, match="登录态已退出"):
        payments_ops._settings_snapshot_for(page, "pwd", "")


def test_dismiss_autocomplete_overlay_never_dispatches_escape():
    scripts: list[str] = []

    class _Frame:
        def run_js(self, script: str):
            scripts.append(script)
            return True

    payments_ops._dismiss_autocomplete_overlay(_Frame())

    assert len(scripts) == 1
    assert "Escape" not in scripts[0]
    assert "keyCode: 27" not in scripts[0]
    assert ".blur" in scripts[0]


def test_fill_inputs_with_refresh_recovers_from_element_lost_error(monkeypatch):
    class ElementLostError(RuntimeError):
        pass

    old_frame = object()
    new_frame = object()
    calls: list[object] = []

    class _Page:
        def get_frames(self, timeout=0):
            return []

    def fake_fill(target_frame, values):
        calls.append(target_frame)
        if target_frame is old_frame:
            raise ElementLostError("The element object is invalid.")
        return {k: True for k in values}

    monkeypatch.setattr(payments_ops, "_fill_inputs_js", fake_fill)
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: new_frame)

    frame, report = payments_ops._fill_inputs_with_refresh(
        _Page(), old_frame, {"cardnumber": "4111"}
    )

    assert frame is new_frame
    assert report == {"cardnumber": True}
    assert calls == [old_frame, new_frame]


def test_open_instrument_manager_clicks_add_on_existing_signup_without_reload(monkeypatch):
    frame = object()
    state = {"navigated": 0, "clicked": [], "found": False}

    class _SignupPage:
        url = "https://payments.google.com/gp/w/home/signup?sctid=123"

    def fake_nav(*args, **kwargs):
        state["navigated"] += 1
        return "0"

    def fake_click(page, text):
        state["clicked"].append(text)
        state["found"] = True
        return True

    def fake_find(page, pattern, **kwargs):
        return frame if state["found"] else None

    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", fake_nav)
    monkeypatch.setattr(payments_ops, "_click_on_any", fake_click)
    monkeypatch.setattr(payments_ops, "_find_frame", fake_find)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    got_frame, authuser = payments_ops._open_instrument_manager(_SignupPage(), "0")

    assert got_frame is frame
    assert authuser == "0"
    assert state["navigated"] == 0
    assert state["clicked"] == ["Add a payment method"]


def test_vietnamese_signup_detected_as_no_profile_and_clicks_primary_cta(monkeypatch):
    state = {"cta_clicked": False, "found": False}
    frame = object()

    class _VietnameseSignupPage:
        url = "https://payments.google.com/gp/w/home/signup?hl=vi"

        def run_js(self, script: str):
            if "document.body.innerText" in script:
                return "Google trung tâm thanh toán\nThêm phương thức thanh toán"
            if "normalizeSelector" in script and "data-accops-signup-cta" not in script:
                return True
            if "data-accops-signup-cta" in script:
                state["cta_clicked"] = True
                state["found"] = True
                return True
            return False

    page = _VietnameseSignupPage()
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [p])
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: frame if state["found"] else None)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    snapshot, authuser = payments_ops._settings_snapshot_for(page, "pwd", "")
    assert authuser == "0"
    assert snapshot.has_profile is False

    got_frame, got_authuser = payments_ops._open_instrument_manager(page, "0")
    assert got_frame is frame
    assert got_authuser == "0"
    assert state["cta_clicked"] is True


def test_vietnamese_settings_iframe_parsed_via_dom_snapshot(monkeypatch):
    class _LocalizedFrame:
        def __init__(self, url: str, text: str, dom_payload):
            self.url = url
            self.text = text
            self.dom_payload = dom_payload

        def run_js(self, script: str):
            if 'input[name="COUNTRY"]' in script:
                return self.dom_payload
            if "document.body.innerText" in script:
                return self.text
            return None

    general = _LocalizedFrame(
        "https://payments.google.com/payments/u/2/embedded_settings?general",
        "Cài đặt chung Ngôn ngữ Tiếng Việt",
        None,
    )
    profile = _LocalizedFrame(
        "https://payments.google.com/payments/u/2/embedded_settings?profile",
        "ID hồ sơ thanh toán\n7343-3662-7548\nQuốc gia/Khu vực\nHoa Kỳ (US)",
        {"country_code": "US", "country_name": "Hoa Kỳ", "profile_id": "7343-3662-7548"},
    )
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "2")
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [general, profile])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))

    snapshot, authuser = payments_ops._settings_snapshot_for(object(), "pwd", "")

    assert authuser == "2"
    assert snapshot.country_code == "US"
    assert snapshot.country_name == "Hoa Kỳ"
    assert snapshot.profile_id == "7343-3662-7548"


def test_select_visible_menu_option_matches_localized_country_and_state_code(monkeypatch):
    selected: list[str] = []

    class _Option:
        def __init__(self, text: str, data_value: str = ""):
            self.text = text
            self._data_value = data_value

        def attr(self, name: str):
            return self._data_value if name == "data-value" else ""

        def click(self):
            selected.append(self.text)

    class _CountryFrame:
        def eles(self, selector: str):
            return [
                _Option("Các đảo nhỏ xa trung tâm thuộc Hoa Kỳ (UM)", "UM"),
                _Option("Hoa Kỳ (US)", "US"),
                _Option("Việt Nam (VN)", "VN"),
            ]

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: _CountryFrame())
    assert payments_ops._select_visible_menu_option(object(), _CountryFrame(), "United States (US)") is True
    assert selected == ["Hoa Kỳ (US)"]

    selected.clear()

    class _StateFrame:
        def eles(self, selector: str):
            return [
                _Option("ニューヨーク", "NY"),
                _Option("ニュージャージー", "NJ"),
            ]

    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: _StateFrame())
    assert payments_ops._select_visible_menu_option(object(), _StateFrame(), "New Jersey") is True
    assert selected == ["ニュージャージー"]


def test_is_us_selection_accepts_localized_caption_and_rejects_mismatch():
    assert payments_ops._is_us_selection("US", "United States (US)") is True
    assert payments_ops._is_us_selection("US", "Hoa Kỳ (US)") is True
    assert payments_ops._is_us_selection("US", "美国 (US)") is True
    assert payments_ops._is_us_selection("US", "Ireland (IE)") is False
    assert payments_ops._is_us_selection("VN", "Việt Nam (VN)") is False


def test_click_save_button_script_supports_localized_and_primary_fallback():
    captured: list[str] = []

    class _Frame:
        def run_js(self, script: str):
            captured.append(script)
            return {"status": "clicked", "text": "Lưu"}

    assert payments_ops._click_save_button(_Frame()) == ("clicked", "Lưu")
    assert "txt === 'lưu'" in captured[0]
    assert ".jfk-button-action" in captured[0]


def test_settings_snapshot_fast_fails_when_vietnamese_account_is_signed_out(monkeypatch):
    class _SignedOutPage:
        url = "https://accounts.google.com/v3/signin/accountchooser?continue=https://payments.google.com"

        def run_js(self, script: str):
            return "Chọn một tài khoản\nuser@gmail.com\nĐã đăng xuất"

    page = _SignedOutPage()
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "")
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", lambda *a, **kw: None)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present", lambda *a, **kw: "")
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    with pytest.raises(PaymentsProtocolError, match="登录态已退出"):
        payments_ops._settings_snapshot_for(page, "pwd", "")


def test_click_auth_continue_skips_selector_fallback_when_password_input_visible(monkeypatch):
    clicks: list[str] = []

    class _PwdSurface:
        url = "https://accounts.google.com/v3/signin/challenge/pwd"

        def run_js(self, script: str):
            if "document.body.innerText" in script:
                return "Nhập mật khẩu của bạn"
            if 'input[type="password"]' in script:
                return True
            if "data-accops-sel-target" in script:
                clicks.append("clicked")
                return True
            return False

    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [_PwdSurface()])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)

    assert payments_ops._click_auth_continue(object()) is False
    assert clicks == []


def test_click_close_profile_link_falls_back_to_dom_selector(monkeypatch):
    selectors: list[str] = []

    class _ViSettingsPage:
        def run_js(self, script: str):
            if "data-accops-sel-target" in script:
                selectors.append(script)
                return True
            return False

    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [_ViSettingsPage()])
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)

    assert payments_ops._click_close_profile_link(object()) is True
    assert len(selectors) == 1
    assert "a.O7FmUb" in selectors[0]
    assert "hSRGPd" in selectors[0]


def test_reauth_prompt_detected_by_url_and_vietnamese_markers(monkeypatch):
    class _UrlSurface:
        url = "https://accounts.google.com/v3/signin/reauthprompt?hl=vi&p=pay_verify"

    class _VnSurface:
        url = "https://payments.google.com/gp/w/home/settings?hl=vi"

        def run_js(self, script: str):
            return "markers[i]" in script

    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    assert payments_ops._is_payments_reauth_prompt(_UrlSurface()) is True
    assert payments_ops._is_payments_reauth_prompt(_VnSurface()) is True


def test_click_auth_continue_handles_vietnamese_reauth_prompt_via_structure(monkeypatch):
    scripts: list[str] = []

    class _VnReauthSurface:
        url = "https://payments.google.com/gp/w/home/settings?hl=vi"

        def run_js(self, script: str):
            scripts.append(script)
            if script.strip() == "return document.body ? document.body.innerText : ''":
                return "Xác minh để xem thông tin thanh toán"
            if "markers[i]" in script:
                return True
            return "data-accops-auth-cta" in script

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [_VnReauthSurface()])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    assert payments_ops._click_auth_continue(object()) is True
    assert any("data-accops-auth-cta" in script for script in scripts)


def test_enter_auth_if_present_uses_totp_pin_on_localized_challenge(monkeypatch):
    entered: list[str] = []
    selectors: list[str] = []

    class _TotpSurface:
        url = "https://accounts.google.com/v3/signin/challenge/totp?hl=vi"

        def ele(self, selector: str, timeout: float = 0.0):
            if "#totpPin" in selector:
                selectors.append(selector)
                return self
            return None

        def run_js(self, script: str):
            return False

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [_TotpSurface()])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(
        payments_ops,
        "enter_totp",
        lambda surface, secret, timeout=0: entered.append(secret) or True,
    )

    assert payments_ops._enter_auth_if_present(object(), "pwd", "totp-secret") == "totp"
    assert entered == ["totp-secret"]
    assert selectors and "#totpPin" in selectors[0]


def test_navigate_wrapper_preserves_reauth_prompt_after_settings_redirect(monkeypatch):
    navigations: list[str] = []

    class _Page:
        url = "https://payments.google.com/gp/w/home/settings?hl=vi"

    page = _Page()

    def navigate(target_page, url, **kwargs):
        navigations.append(url)
        if "/home/settings" in url:
            target_page.url = (
                "https://accounts.google.com/v3/signin/reauthprompt?hl=vi&p=pay_verify"
            )
        return True

    monkeypatch.setattr(payments_ops, "safe_navigate", navigate)
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda surface: [surface])

    payments_ops._navigate_payments_wrapper(page, payments_ops.PAYMENTS_SETTINGS_PATH)

    assert len(navigations) == 1
    assert "home/settings" in navigations[0]


def test_settings_content_recognizes_vietnamese_labels():
    live_vi = (
        "Hồ sơ thanh toán\n"
        "MÃ HỒ SƠ THANH TOÁN\n"
        "2961-0385-3183\n"
        "QUỐC GIA/VÙNG\n"
        "Hoa Kỳ (US)"
    )
    assert payments_ops._is_settings_content(live_vi)
    parsed = payments_ops.parse_settings_text(live_vi)
    assert parsed.country_code == "US"
    assert parsed.profile_id == "2961-0385-3183"
    assert payments_ops._is_settings_content(
        "Quốc gia/Khu vực Hoa Kỳ (US)\nID hồ sơ thanh toán 2961-0385-3183"
    )
    assert payments_ops._is_settings_content("国家/地区 美国 (US)\n付款资料 ID 2961-0385-3183")


def test_vietnamese_totp_challenge_skips_label_click_and_fills_code(monkeypatch):
    entered: list[str] = []

    class _VnTotpChallenge:
        url = "https://accounts.google.com/v3/signin/challenge/totp?hl=vi"

        def run_js(self, script: str):
            if script.strip() == "return document.body ? document.body.innerText : ''":
                return "Xác minh danh tính của bạn\nNhập mã xác minh\nTiếp theo"
            return "#totpPin" in script and 'input[type="password"]' in script

        def ele(self, selector: str, timeout: float = 0.0):
            if "#totpPin" in selector:
                return self
            return None

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [_VnTotpChallenge()])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(
        payments_ops,
        "enter_totp",
        lambda surface, secret, timeout=0: entered.append(secret) or True,
    )

    assert payments_ops._click_auth_continue(object()) is False
    assert payments_ops._enter_auth_if_present(object(), "pwd", "totp-secret") == "totp"
    assert entered == ["totp-secret"]


def test_find_settings_frame_aborts_immediately_on_reauthprompt(monkeypatch):
    sleeps: list[float] = []

    class _ReauthPage:
        url = "https://payments.google.com/gp/w/home/reauthprompt?hl=en&rtrp=/home/settings"

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda sec: sleeps.append(sec))

    result = payments_ops._find_settings_frame(
        _ReauthPage(),
        timeout=12.0,
        stop_on_interrupt=True,
    )

    assert result is None
    assert sleeps == []


def test_settings_snapshot_does_not_reload_when_reauth_returns_to_settings(monkeypatch):
    payments = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/0/embedded_settings?profile",
        "PAYMENTS PROFILE ID 1303-0854-2431 COUNTRY/REGION United States (US)",
    )
    nav_calls: list[str] = []
    find_calls = 0
    state = {"url": "https://accounts.google.com/v3/signin/challenge/totp?hl=en", "authed": False}

    class _Page:
        @property
        def url(self) -> str:
            return state["url"]

    def navigate(page, route, *args, **kwargs):
        nav_calls.append(route)
        return "0"

    def enter_auth(page, pwd, totp):
        if not state["authed"]:
            state["authed"] = True
            state["url"] = "https://payments.google.com/gp/w/home/settings?hl=en"
            return "totp"
        return ""

    def find_frame(page, *, timeout=20.0, cancel_token=None, stop_on_interrupt=False):
        nonlocal find_calls
        find_calls += 1
        # 模拟回跳 Settings 后 iframe 需要稍等才挂载完成
        if state["authed"] and find_calls >= 3:
            return payments
        return None

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", navigate)
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda page: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", find_frame)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present", enter_auth)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    snapshot, authuser = payments_ops._settings_snapshot_for(
        _Page(),
        "password",
        "totp-secret",
    )

    assert nav_calls == [payments_ops.PAYMENTS_SETTINGS_PATH]
    assert authuser == "0"
    assert snapshot.country_code == "US"
    assert snapshot.profile_id == "1303-0854-2431"


def test_settings_snapshot_extends_deadline_after_slow_reauth(monkeypatch):
    payments = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/0/embedded_settings?profile",
        "PAYMENTS PROFILE ID 1303-0854-2431 COUNTRY/REGION United States (US)",
    )
    clock = {"now": 1000.0}
    state = {
        "url": "https://accounts.google.com/v3/signin/challenge/totp?hl=en",
        "authed": False,
        "returned_at": None,
    }
    nav_calls: list[str] = []

    class _Page:
        @property
        def url(self) -> str:
            return state["url"]

    def fake_monotonic() -> float:
        return clock["now"]

    def fake_sleep(seconds: float) -> None:
        clock["now"] += seconds

    def navigate(page, route, *args, **kwargs):
        nav_calls.append(route)
        return "0"

    def enter_auth(page, pwd, totp):
        if not state["authed"]:
            # 模拟 TOTP 挑战阶段耗掉 58 秒，险些耗尽原始 60 秒 deadline
            clock["now"] += 58.0
            state["authed"] = True
            state["url"] = "https://payments.google.com/gp/w/home/settings?hl=en"
            state["returned_at"] = clock["now"]
            return "totp"
        return ""

    def find_frame(page, *, timeout=20.0, cancel_token=None, stop_on_interrupt=False):
        if state["returned_at"] is not None and clock["now"] - state["returned_at"] >= 5.0:
            return payments
        clock["now"] += min(timeout, 1.0)
        return None

    monkeypatch.setattr(payments_ops.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(payments_ops.time, "sleep", fake_sleep)
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", navigate)
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda page: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", find_frame)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present", enter_auth)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    snapshot, authuser = payments_ops._settings_snapshot_for(
        _Page(),
        "password",
        "totp-secret",
    )

    assert nav_calls == [payments_ops.PAYMENTS_SETTINGS_PATH]
    assert authuser == "0"
    assert snapshot.country_code == "US"
    assert snapshot.profile_id == "1303-0854-2431"
    assert clock["now"] > 1060.0


def test_enter_auth_if_present_ignores_payments_hidden_tel_and_password_inputs(monkeypatch):
    called: list[str] = []

    class _PaymentsSettingsIframe:
        url = "https://payments.google.com/payments/u/0/embedded_settings?hl=en"

        def ele(self, selector: str, timeout: float = 0.0):
            if 'input[type="tel"]' in selector or 'input[type="password"]' in selector:
                return self
            return None

        def run_js(self, script: str):
            # 模拟 payments iframe 中隐藏的 POSTAL_CODE / password 表单字段
            return False

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [_PaymentsSettingsIframe()])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(
        payments_ops,
        "enter_password",
        lambda *a, **kw: called.append("password") or True,
    )
    monkeypatch.setattr(
        payments_ops,
        "enter_totp",
        lambda *a, **kw: called.append("totp") or True,
    )

    assert payments_ops._enter_auth_if_present(object(), "pwd", "totp-secret") == ""
    assert called == []


def test_settings_snapshot_uses_grace_wait_when_already_on_settings(monkeypatch):
    payments = _FakeSettingsFrame(
        "https://payments.google.com/payments/u/0/embedded_settings?profile",
        "PAYMENTS PROFILE ID 1303-0854-2431 COUNTRY/REGION United States (US)",
    )
    grace_timeouts: list[float] = []
    clock = {"now": 2000.0}

    class _SettingsPage:
        url = "https://payments.google.com/gp/w/home/settings?hl=en"

    def fake_monotonic() -> float:
        val = clock["now"]
        # 初始 start_time 后迅速越过 60 秒循环 deadline，直接检验宽限等待分支
        clock["now"] += 70.0
        return val

    def find_frame(page, *, timeout=20.0, cancel_token=None, stop_on_interrupt=False):
        grace_timeouts.append(timeout)
        if timeout >= 15.0:
            return payments
        return None

    monkeypatch.setattr(payments_ops.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda page: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", find_frame)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    snapshot, authuser = payments_ops._settings_snapshot_for(_SettingsPage(), "pwd", "")

    assert grace_timeouts == [12, 15.0]
    assert authuser == "0"
    assert snapshot.country_code == "US"
    assert snapshot.profile_id == "1303-0854-2431"


def test_settings_snapshot_fast_fails_on_expired_servicelogin_iframe_401(monkeypatch):
    class _ExpiredIframe:
        url = (
            "https://accounts.google.com/ServiceLogin?passive=1209600&osid=1"
            "&continue=https://payments.google.com/payments/u/0/embedded_settings"
        )

        def run_js(self, script: str):
            return "401. That’s an error. The server cannot process the request because it is malformed."

    class _SettingsShellPage:
        url = "https://payments.google.com/gp/w/home/settings?hl=en"

        def run_js(self, script: str):
            return "Settings"

    page = _SettingsShellPage()
    expired = _ExpiredIframe()
    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_is_no_profile_landing", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_find_settings_frame", lambda *a, **kw: None)
    monkeypatch.setattr(payments_ops, "_click_on_any", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_click_auth_continue", lambda *a, **kw: False)
    monkeypatch.setattr(payments_ops, "_enter_auth_if_present", lambda *a, **kw: "")
    monkeypatch.setattr(payments_ops, "_surfaces", lambda p: [page, expired])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    assert payments_ops._settings_frames(page) == []
    with pytest.raises(PaymentsProtocolError, match="登录态已退出"):
        payments_ops._settings_snapshot_for(page, "pwd", "")


def test_inspect_wipeout_frame_detects_google_ads_blocker():
    class _BlockedFrame:
        def run_js(self, script: str):
            return {
                "has_reason": False,
                "has_confirm_form": False,
                "has_error_form": True,
                "has_blocked_text": True,
                "text": (
                    "Close your payments profile\n"
                    "Before your payments profile can be closed, please resolve the following issues.\n"
                    "You have active subscriptions or services. To close your payments profile, "
                    "you'll need to close them first.\n"
                    "Google Ads\nLearn how to close\nOK"
                ),
                "links": ["https://support.google.com/google-ads/answer/2424604?hl=en_US"],
            }

    state = payments_ops._inspect_wipeout_frame(_BlockedFrame())
    assert state["status"] == "blocked"
    assert state["has_google_ads"] is True
    assert state["services"] == ["Google Ads"]
    assert state["non_ads_services"] == []


def test_inspect_wipeout_frame_detects_ready_confirmation_form():
    class _ReadyFrame:
        def run_js(self, script: str):
            return {
                "has_reason": True,
                "has_confirm_form": True,
                "has_error_form": False,
                "has_blocked_text": False,
                "text": "Close your payments profile\nWhy are you closing your payments profile?",
                "links": [],
            }

    state = payments_ops._inspect_wipeout_frame(_ReadyFrame())
    assert state["status"] == "ready"
    assert state["has_google_ads"] is False


def test_cancel_single_google_ads_account_expands_and_confirms_without_keep(monkeypatch):
    clicked_actions: list[str] = []
    state = {"expanded": False, "dialog_open": False, "canceled": False}

    class _AdsTab:
        url = "https://ads.google.com/aw/settings/account?ocid=8428801916&authuser=0&hl=en"

    def fake_read_panel(tab):
        if state["canceled"]:
            return {
                "present": True,
                "expanded": True,
                "header_text": "账号状态 您的账号已撤销",
                "editor_text": "账号状态 您的账号已撤销 重新激活我的账号",
                "btn_yes_visible": True,
                "btn_yes_text": "重新激活我的账号",
                "dialog_open": False,
                "dialog_text": "",
                "dialog_cancel_visible": False,
                "dialog_cancel_text": "",
                "dialog_keep_visible": False,
            }
        return {
            "present": True,
            "expanded": state["expanded"],
            "header_text": "账号状态 您的账号有效。",
            "editor_text": "账号状态 您的账号有效。 如果您撤销账号，您的广告将停止投放",
            "btn_yes_visible": state["expanded"],
            "btn_yes_text": "撤销我的账号" if state["expanded"] else "",
            "dialog_open": state["dialog_open"],
            "dialog_text": "要撤销此账号吗？ 保留账号 撤销账号" if state["dialog_open"] else "",
            "dialog_cancel_visible": state["dialog_open"],
            "dialog_cancel_text": "撤销账号" if state["dialog_open"] else "",
            "dialog_keep_visible": state["dialog_open"],
        }

    def fake_click_selector(tab, selector: str):
        clicked_actions.append(selector)
        assert "keep-button" not in selector
        if "account-status-editor .header" in selector:
            state["expanded"] = True
            return True
        if "btn-yes" in selector:
            state["dialog_open"] = True
            return True
        if "cancel-button" in selector:
            state["dialog_open"] = False
            state["canceled"] = True
            return True
        return False

    monkeypatch.setattr(payments_ops, "_read_ads_status_panel", fake_read_panel)
    monkeypatch.setattr(payments_ops, "_click_selector", fake_click_selector)
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)

    outcome = payments_ops._cancel_single_google_ads_account(_AdsTab(), "pwd", "")
    assert outcome == "canceled"
    assert len(clicked_actions) == 3
    assert "account-status-editor .header" in clicked_actions[0]
    assert "btn-yes" in clicked_actions[1]
    assert "cancel-button" in clicked_actions[2]


def test_cancel_single_google_ads_account_skips_already_canceled_without_reactivate(monkeypatch):
    clicks: list[str] = []

    class _AdsTab:
        url = "https://ads.google.com/aw/settings/account?ocid=8428801916&hl=en"

    monkeypatch.setattr(
        payments_ops,
        "_read_ads_status_panel",
        lambda tab: {
            "present": True,
            "expanded": True,
            "header_text": "Account status Canceled",
            "editor_text": "Your account is canceled. Reactivate my account",
            "btn_yes_visible": True,
            "btn_yes_text": "Reactivate my account",
            "dialog_open": False,
            "dialog_text": "",
            "dialog_cancel_visible": False,
            "dialog_cancel_text": "",
            "dialog_keep_visible": False,
        },
    )
    monkeypatch.setattr(
        payments_ops,
        "_click_selector",
        lambda tab, selector: clicks.append(selector) or True,
    )
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    outcome = payments_ops._cancel_single_google_ads_account(_AdsTab(), "pwd", "")
    assert outcome == "already_canceled"
    assert clicks == []


def test_ads_panel_already_canceled_matches_real_account_canceled_header():
    panel = {
        "present": True,
        "expanded": False,
        "header_text": "Account status Account: Canceled expand_less",
        "editor_text": "Account status Account: Canceled expand_less",
        "btn_yes_visible": False,
        "btn_yes_text": "",
        "dialog_open": False,
    }
    assert payments_ops._is_ads_panel_already_canceled(panel) is True

    active_panel = {
        "present": True,
        "expanded": True,
        "header_text": "账号状态 您的账号有效。",
        "editor_text": "账号状态 您的账号有效。 如果您撤销账号，您的广告将停止投放 撤销我的账号",
        "btn_yes_visible": True,
        "btn_yes_text": "撤销我的账号",
        "dialog_open": False,
    }
    assert payments_ops._is_ads_panel_already_canceled(active_panel) is False


def test_read_ads_status_panel_ignores_unrelated_dialogs_in_js():
    captured_js: list[str] = []

    class _Tab:
        def run_js(self, script: str):
            captured_js.append(script)
            return {
                "present": True,
                "expanded": False,
                "header_text": "Account status Account: Canceled expand_less",
                "editor_text": "Account status Account: Canceled expand_less",
                "btn_yes_visible": False,
                "btn_yes_text": "",
                "dialog_open": False,
                "dialog_text": "",
                "dialog_cancel_visible": False,
                "dialog_cancel_text": "",
                "dialog_keep_visible": False,
            }

    panel = payments_ops._read_ads_status_panel(_Tab())
    assert panel["dialog_open"] is False
    assert len(captured_js) == 1
    assert "material-button.cancel-button" in captured_js[0]
    assert "material-button.keep-button" in captured_js[0]


def test_cancel_google_ads_accounts_handles_selectaccount_multi_account(monkeypatch):
    navigated: list[str] = []
    closed = {"count": 0}

    class _FakeAdsTab:
        url = "https://ads.google.com/nav/selectaccount"

        def run_js(self, script: str):
            if "a[href*=\"ocid=\"]" in script:
                return [
                    {
                        "href": "https://ads.google.com/aw/overview?ocid=111&authuser=0",
                        "ocid": "",
                        "canceled": True,
                        "text": "Old Account 111-111-1111 Canceled",
                    },
                    {
                        "href": "https://ads.google.com/aw/overview?ocid=222&authuser=0",
                        "ocid": "",
                        "canceled": False,
                        "text": "Active Account 222-222-2222",
                    },
                    {
                        "href": "https://ads.google.com/aw/overview?ocid=333&authuser=0",
                        "ocid": "",
                        "canceled": False,
                        "text": "Active Account 333-333-3333",
                    },
                ]
            return []

        def close(self):
            closed["count"] += 1

    tab = _FakeAdsTab()

    class _Page:
        def new_tab(self):
            return tab

    outcomes = iter(["selectaccount", "canceled", "canceled"])

    monkeypatch.setattr(
        payments_ops,
        "safe_navigate",
        lambda target, url, **kw: navigated.append(url) or True,
    )
    monkeypatch.setattr(
        payments_ops,
        "_cancel_single_google_ads_account",
        lambda *a, **kw: next(outcomes),
    )

    result = payments_ops._cancel_google_ads_accounts(_Page(), "pwd", "", authuser="0")
    assert result == {"canceled": 2, "already_canceled": 0}
    assert closed["count"] == 1
    assert navigated == [
        "https://ads.google.com/aw/settings/account?hl=en&authuser=0",
        "https://ads.google.com/aw/settings/account?ocid=222&hl=en&authuser=0",
        "https://ads.google.com/aw/settings/account?ocid=333&hl=en&authuser=0",
    ]


def test_close_old_profile_auto_cancels_google_ads_and_retries_success(monkeypatch):
    steps: list[tuple[str, str, str]] = []
    ads_calls: list[str] = []
    replay_calls: list[tuple[str, str]] = []
    primary_clicks = {"count": 0}

    class _BlockedFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""

    class _ReadyFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""

    blocked_frame = _BlockedFrame()
    ready_frame = _ReadyFrame()
    frames = iter([blocked_frame, ready_frame])
    states = iter([
        {
            "status": "blocked",
            "has_google_ads": True,
            "services": ["Google Ads"],
            "non_ads_services": [],
            "text": "You have active subscriptions or services. Google Ads",
            "links": ["https://support.google.com/google-ads/answer/2424604"],
        },
        {
            "status": "ready",
            "has_google_ads": False,
            "services": [],
            "non_ads_services": [],
            "text": "Why are you closing your payments profile?",
            "links": [],
        },
    ])

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout?submit=1"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            replay_calls.append((captured.url, referer))
            return _FakeResp()

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_authenticate_until", lambda *a, **kw: next(frames))
    monkeypatch.setattr(payments_ops, "_wait_wipeout_state", lambda *a, **kw: next(states))
    monkeypatch.setattr(
        payments_ops,
        "_cancel_google_ads_accounts",
        lambda page, pwd, totp, **kw: ads_calls.append(kw.get("authuser", "")) or {"canceled": 1, "already_canceled": 0},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_click_primary_action_button",
        lambda frame: primary_clicks.__setitem__("count", primary_clicks["count"] + 1) or True,
    )
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda frame, pattern, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit",
            body="s7e_1=ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda page: _FakeAPI())
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *a: None)
    monkeypatch.setattr(payments_ops, "_sleep_cancellable", lambda *a, **kw: True)

    tracker = payments_ops.StepTracker(
        "payments_country",
        lambda ev: steps.append((ev["name"], ev["status"], ev.get("message", ""))),
    )
    authuser, status_code = payments_ops._close_old_profile(
        object(),
        "pwd",
        "",
        authuser="0",
        tracker=tracker,
    )

    assert authuser == "0"
    assert status_code == 200
    assert ads_calls == ["0"]
    assert primary_clicks["count"] == 0
    assert len(replay_calls) == 1
    assert any("Google Ads" in step_name for step_name, _, _ in steps)


def test_close_old_profile_fails_fast_on_non_ads_subscription_blocker(monkeypatch):
    ads_called = {"count": 0}
    capture_called = {"count": 0}

    class _BlockedFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_authenticate_until", lambda *a, **kw: _BlockedFrame())
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {
            "status": "blocked",
            "has_google_ads": False,
            "services": ["Google Cloud"],
            "non_ads_services": ["Google Cloud"],
            "text": "You have active subscriptions or services. Google Cloud",
            "links": ["https://support.google.com/cloud/answer/123"],
        },
    )
    monkeypatch.setattr(
        payments_ops,
        "_cancel_google_ads_accounts",
        lambda *a, **kw: ads_called.__setitem__("count", ads_called["count"] + 1) or {"canceled": 0, "already_canceled": 0},
    )
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: capture_called.__setitem__("count", capture_called["count"] + 1) or None,
    )

    with pytest.raises(PaymentsProtocolError, match="Google Cloud"):
        payments_ops._close_old_profile(object(), "pwd", "", authuser="0")

    assert ads_called["count"] == 0
    assert capture_called["count"] == 0


def test_close_old_profile_survives_frame_lost_after_submit_using_cached_referer_and_html(monkeypatch):
    replayed: list[tuple[str, str, str]] = []

    class _DetachingFrame:
        def __init__(self):
            self.detached = False

        @property
        def url(self):
            if self.detached:
                raise RuntimeError("The element object is invalid.")
            return "https://payments.google.com/payments/u/0/wipeout?hl=en"

        @property
        def html(self):
            if self.detached:
                raise RuntimeError("The element object is invalid.")
            return "<html>cached-wipeout-html</html>"

    frame = _DetachingFrame()

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout/submit"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            replayed.append((captured.url, captured.body, referer))
            return _FakeResp()

    def fake_wait_capture(target_frame, pattern, **kw):
        # 模拟点击提交瞬间 wipeout iframe 被销毁
        target_frame.detached = True
        return None

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_authenticate_until", lambda *a, **kw: frame)
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {"status": "ready", "has_google_ads": False, "services": [], "non_ads_services": [], "text": "", "links": []},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda f: None)
    monkeypatch.setattr(payments_ops, "_wait_capture", fake_wait_capture)
    monkeypatch.setattr(payments_ops, "parse_payments_frame_state", lambda html: {"html": html})
    monkeypatch.setattr(payments_ops, "build_close_payload", lambda state: {"s7e_1": state["html"]})
    monkeypatch.setattr(payments_ops, "build_wipeout_submit_url", lambda ref: f"{ref}&submit=1")
    monkeypatch.setattr(payments_ops, "_payments_api", lambda page: _FakeAPI())
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    authuser, status_code = payments_ops._close_old_profile(object(), "pwd", "", authuser="0")

    assert authuser == "0"
    assert status_code == 200
    assert len(replayed) == 1
    assert replayed[0][0] == "https://payments.google.com/payments/u/0/wipeout?hl=en&submit=1"
    assert "cached-wipeout-html" in replayed[0][1]
    assert replayed[0][2] == "https://payments.google.com/payments/u/0/wipeout?hl=en"


def test_close_old_profile_rebuilds_submit_body_when_iframe_state_is_available(monkeypatch):
    replayed: list[CapturedRequest] = []

    class _Frame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = (
            '<div data-response-context="[124,&quot;fresh-context&quot;]" '
            'data-session-data="fresh-session">'
            '<div id="confirmationForm-1" data-data-token="fresh-form-token"></div>'
            '<input name="xsrf" value="fresh-xsrf">'
            "</div>"
        )

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout/submit"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            replayed.append(captured)
            return _FakeResp()

    monkeypatch.setattr(payments_ops, "_navigate_payments_wrapper", lambda *a, **kw: "0")
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_authenticate_until", lambda *a, **kw: _Frame())
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {
            "status": "ready",
            "has_google_ads": False,
            "services": [],
            "non_ads_services": [],
            "text": "",
            "links": [],
        },
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit?signed=1",
            body="xsrf=browser-xsrf&msg=[]&compat-field=keep-me",
            headers={"x-browser-token": "dynamic"},
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda page: _FakeAPI())
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    authuser, status_code = payments_ops._close_old_profile(
        object(),
        "pwd",
        "",
        authuser="0",
    )

    assert authuser == "0"
    assert status_code == 200
    assert len(replayed) == 1
    assert replayed[0].url.endswith("?signed=1")
    assert replayed[0].headers == {"x-browser-token": "dynamic"}
    fields = dict(parse_qsl(replayed[0].body, keep_blank_values=True))
    assert fields["xsrf"] == "fresh-xsrf"
    assert fields["compat-field"] == "keep-me"
    msg = json.loads(fields["msg"])
    assert msg[0][1] == "fresh-context"
    assert msg[1][1][0][1] == "fresh-form-token"


def test_save_credit_card_survives_frame_lost_after_capture_using_cached_referer(monkeypatch):
    replayed: list[tuple[str, str, str]] = []

    class _DetachingInstrumentFrame:
        def __init__(self):
            self.detached = False

        @property
        def url(self):
            if self.detached:
                raise RuntimeError("The element object is invalid.")
            return "https://payments.google.com/payments/u/0/embedded/instrument_manager?hl=en"

    frame = _DetachingInstrumentFrame()

    class _FakeResp:
        text = "{}"

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            replayed.append((captured.url, referer, captured.body))
            return _FakeResp()

    def fake_read_capture(target_frame):
        target_frame.detached = True
        browser_config = {
            **CONFIG,
            "cardholder_name": "Browser Stale Name",
            "address_line1": "Old Browser Address",
            "card_number": "4000000000000002",
        }
        return CapturedRequest(
            url="https://payments.google.com/payments/u/0/embedded/instrument_manager/save",
            body=_dynamic_instrument_body(browser_config),
        )

    monkeypatch.setattr(payments_ops, "_open_instrument_manager", lambda *a, **kw: (frame, "0"))
    monkeypatch.setattr(payments_ops, "_fill_instrument_form", lambda page, f, cfg: (f, {}))
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(payments_ops, "_activate_xhr_capture", lambda *a, **kw: True)
    monkeypatch.setattr(payments_ops, "_click_save_button", lambda f: ("clicked", ""))
    monkeypatch.setattr(payments_ops, "_read_capture", fake_read_capture)
    monkeypatch.setattr(payments_ops, "_payments_api", lambda page: _FakeAPI())
    monkeypatch.setattr(
        payments_ops,
        "parse_save_response",
        lambda text: SaveInstrumentResult(
            accepted=True,
            payment_method_rejected=False,
            provider_error_code="",
            message="ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: surface.url)

    result, authuser, replayed_flag = payments_ops._save_credit_card(
        object(),
        CONFIG,
        authuser="0",
        password="pwd",
        totp_secret="",
    )

    assert result.accepted is True
    assert authuser == "0"
    assert replayed_flag is True
    assert len(replayed) == 1
    replay_url, replay_referer, replay_body = replayed[0]
    assert replay_url.endswith("/embedded/instrument_manager/save")
    assert replay_referer.endswith("/embedded/instrument_manager?hl=en")
    fields = dict(parse_qsl(replay_body, keep_blank_values=True))
    msg = json.loads(fields["msg"])
    card = msg[3][1][0]
    assert fields["xsrf"] == "dynamic-xsrf"
    assert fields["3.1.0.0"] == CONFIG["card_number"]
    assert msg[0][3][1][3][0] == "!dynamic-botguard-token"
    assert card[8] == CONFIG["cardholder_name"]
    assert card[9][0][13] == [CONFIG["address_line1"]]


def test_save_credit_card_unblocks_capture_and_logs_redacted_structure_on_rebuild_error(
    monkeypatch, caplog
):
    frame = object()
    capture_block_calls: list[bool] = []
    bad_body = urlencode(
        {
            "xsrf": "secret-xsrf-999",
            "3.1.0.0": "4000000000000002",
            "3.1.0.1": "999",
            "msg": json.dumps(
                [
                    [None, "s", None, [None, [None, None, None, ["!secret-bg"]]]],
                    None,
                    None,
                    [
                        None,
                        [
                            [
                                "__secure_field__4fa1d0a7",
                                "__secure_field__4fa1d0a7",
                                1,
                                2028,
                                None,
                                "0002",
                                None,
                                "__s7e_data__61bb463a",
                                "Secret Name",
                                None,
                                "tok",
                                "0.buyertos/US/6/22/en",
                                "creditCardForm-1",
                            ]
                        ],
                    ],
                ]
            ),
        }
    )

    monkeypatch.setattr(payments_ops, "_open_instrument_manager", lambda *a, **kw: (frame, "0"))
    monkeypatch.setattr(payments_ops, "_fill_instrument_form", lambda page, f, cfg: (f, {}))
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: frame)
    monkeypatch.setattr(payments_ops, "_activate_xhr_capture", lambda *a, **kw: True)
    monkeypatch.setattr(
        payments_ops,
        "_set_capture_block",
        lambda target_frame, block: capture_block_calls.append(block),
    )
    monkeypatch.setattr(payments_ops, "_click_save_button", lambda f: ("clicked", "Save"))
    monkeypatch.setattr(
        payments_ops,
        "_read_capture",
        lambda f: CapturedRequest(
            url="https://payments.google.com/efe/payments/u/0/instrument_manager_save_page",
            body=bad_body,
        ),
    )
    monkeypatch.setattr(
        payments_ops, "safe_url", lambda *a: "https://payments.google.com/embedded/instrument_manager"
    )

    with caplog.at_level("WARNING"), pytest.raises(
        PaymentsProtocolError, match="捕获的绑卡请求缺少账单地址结构"
    ):
        payments_ops._save_credit_card(
            object(), CONFIG, authuser="0", password="pwd", totp_secret=""
        )

    assert capture_block_calls == [False]
    warning_text = "\n".join(caplog.messages)
    assert "无法重建绑卡协议请求" in warning_text
    assert "keys=['3.1.0.0', '3.1.0.1', 'msg', 'xsrf']" in warning_text
    for secret in ("secret-xsrf-999", "4000000000000002", "!secret-bg", "Secret Name"):
        assert secret not in warning_text


def test_enter_auth_if_present_switches_dp_to_2fa_and_skips_auth_continue_on_pk(monkeypatch):
    """Payments 重验证遇 challenge/dp 时走 switch_challenge_to_totp，且 _click_auth_continue 不误点 Passkey。"""
    class _ChallengeSurface:
        def __init__(self, url: str):
            self.url = url

        def ele(self, selector: str, timeout: float = 0):
            return None

    dp_surface = _ChallengeSurface("https://accounts.google.com/v3/signin/challenge/dp?TL=pay1")
    sel_surface = _ChallengeSurface("https://accounts.google.com/v3/signin/challenge/selection?TL=pay1")
    pk_surface = _ChallengeSurface("https://accounts.google.com/v3/signin/challenge/pk?TL=pay1")

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [page])

    called: list[str] = []

    def fake_switch(surface, secret):
        called.append(surface.url)
        if "challenge/dp" in surface.url:
            return "clicked_try_another_way"
        if "challenge/selection" in surface.url:
            return "totp_submitted"
        return ""

    monkeypatch.setattr(payments_ops, "switch_challenge_to_totp", fake_switch)
    assert payments_ops._enter_auth_if_present(dp_surface, "pwd", "JBSWY3DPEHPK3PXP") == "clicked_try_another_way"
    assert payments_ops._enter_auth_if_present(sel_surface, "pwd", "JBSWY3DPEHPK3PXP") == "totp"
    assert len(called) == 2

    # _click_auth_continue 不得在 challenge/pk 上点击 Continue
    clicked_texts: list[str] = []
    monkeypatch.setattr(payments_ops, "_click_reauth_prompt_cta", lambda s: False)
    monkeypatch.setattr(payments_ops, "_visible_text", lambda s: "Verify it's you Continue")
    monkeypatch.setattr(payments_ops, "_has_visible_auth_input", lambda s: False)
    monkeypatch.setattr(payments_ops, "_click_text", lambda s, label, **kw: clicked_texts.append(label) or True)
    assert payments_ops._click_auth_continue(pk_surface) is False
    assert clicked_texts == []


def test_signin_window_waiting_modal_never_triggers_reauth_cta_or_cancel(monkeypatch):
    """Settings 出现『Please verify it's you in the new sign-in window / Cancel verification』等待框时，不得误点任何按钮。"""
    clicked: list[str] = []

    class _WaitingSettingsTab:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"

        def run_js(self, script: str):
            if "document.readyState" in script:
                return "complete"
            if "document.body.innerText" in script:
                return (
                    "Verify it’s you\n"
                    "Please verify it’s you in the new sign-in window. "
                    "If you don’t want to verify now, you can cancel verification.\n"
                    "Cancel verification"
                )
            if "data-accops-auth-cta" in script or "data-accops-click-target" in script:
                clicked.append("clicked")
                return True
            return False

    surface = _WaitingSettingsTab()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [surface])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)

    assert payments_ops._is_signin_window_waiting_modal(surface) is True
    assert payments_ops._is_payments_reauth_prompt(surface) is False
    assert payments_ops._click_auth_continue(object()) is False
    assert clicked == []


def test_click_auth_continue_skips_animating_pwd_totp_and_loading_popup(monkeypatch):
    """challenge/pwd 与 challenge/totp 在输入框滑入前（不可见时），绝不能触发兜底点击 Next/Forgot password。"""
    clicked: list[str] = []

    class _AnimatingPopup:
        def __init__(self, url: str, ready_state: str = "complete"):
            self.url = url
            self.ready_state = ready_state

        def run_js(self, script: str):
            if "document.readyState" in script:
                return self.ready_state
            if "document.body.innerText" in script:
                return "Verify it's you\nNext"
            if "data-accops-sel-target" in script or "data-accops-click-target" in script:
                clicked.append(self.url)
                return True
            return False

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)

    for url, state in (
        ("https://accounts.google.com/v3/signin/challenge/pwd?TL=1", "complete"),
        ("https://accounts.google.com/v3/signin/challenge/totp?TL=1", "complete"),
        ("https://accounts.google.com/v3/signin/reauthprompt?TL=1", "loading"),
    ):
        popup = _AnimatingPopup(url, state)
        monkeypatch.setattr(payments_ops, "_surfaces", lambda page, p=popup: [p])
        assert payments_ops._click_auth_continue(object()) is False

    assert clicked == []


def test_enter_auth_ignores_hidden_password_on_accounts_totp_and_prioritizes_popup(monkeypatch):
    """accounts.google.com 弹窗里的隐藏 hiddenPassword 不得抢占密码分支或饿死 TOTP，且弹窗优先于主 Settings 页。"""
    actions: list[str] = []
    brought_to_front: list[str] = []

    class _MainSettingsPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"

        def ele(self, selector: str, timeout: float = 0):
            return None

    class _TotpPopupWithHiddenPassword:
        url = "https://accounts.google.com/v3/signin/challenge/totp?TL=1"

        def run_cdp(self, cmd: str):
            brought_to_front.append(cmd)

        def ele(self, selector: str, timeout: float = 0):
            # 模拟 Google 登录页中同时存在的隐藏 hiddenPassword 和真实 totpPin
            if 'input[type="password"]' in selector or "#totpPin" in selector:
                return self
            return None

        def run_js(self, script: str):
            if "document.readyState" in script:
                return "complete"
            if "has_visible" in script:
                if "#totpPin" in script:
                    return {"has_visible": True}
                return {"has_visible": False}
            return False

    main = _MainSettingsPage()
    popup = _TotpPopupWithHiddenPassword()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [main, popup])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(
        payments_ops,
        "enter_password",
        lambda *a, **kw: actions.append("password") or True,
    )
    monkeypatch.setattr(
        payments_ops,
        "enter_totp",
        lambda surface, secret, timeout=0: actions.append(f"totp:{surface.url}") or True,
    )

    assert payments_ops._enter_auth_if_present(main, "pwd", "SECRET123") == "totp"
    assert actions == [f"totp:{popup.url}"]
    assert brought_to_front == ["Page.bringToFront"]


def test_enter_auth_handles_hidden_password_on_challenge_pwd_mid_animation(monkeypatch):
    """challenge/pwd 动画过渡期仅有隐藏 hiddenPassword 时跳过，等可见后再输入。"""
    called: list[str] = []
    visible_flag = {"ready": False}

    class _PwdPopup:
        url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=1"

        def ele(self, selector: str, timeout: float = 0):
            if 'input[type="password"]' in selector:
                return self
            return None

        def run_js(self, script: str):
            if "document.readyState" in script:
                return "complete"
            if "has_visible" in script:
                return {"has_visible": visible_flag["ready"]}
            return False

    popup = _PwdPopup()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [popup])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(
        payments_ops,
        "enter_password",
        lambda *a, **kw: called.append("password") or True,
    )

    assert payments_ops._enter_auth_if_present(object(), "pwd", "") == ""
    assert called == []

    visible_flag["ready"] = True
    assert payments_ops._enter_auth_if_present(object(), "pwd", "") == "password"
    assert called == ["password"]


def test_enter_auth_handles_accountchooser_in_reauth_popup(monkeypatch):
    """重验证弹窗落到 accountchooser 时自动点击目标账号项。"""
    js_calls: list[str] = []

    class _ChooserPopup:
        url = "https://accounts.google.com/v3/signin/accountchooser?flowName=GlifWebSignIn"

        def run_js(self, script: str):
            if "document.readyState" in script:
                return "complete"
            if "[data-identifier]" in script:
                js_calls.append(script)
                return True
            return False

    popup = _ChooserPopup()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [popup])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)

    result = payments_ops._enter_auth_if_present_with_context(
        object(), "pwd", "", email="target@gmail.com"
    )
    assert result == "accountchooser"
    assert js_calls and "target@gmail.com" in js_calls[0]


def test_authenticate_until_fast_fails_on_popup_recaptcha(monkeypatch):
    """重验证弹窗触发 reCAPTCHA 时立即报错并置顶弹窗，不空等 65 秒。"""
    cdp_cmds: list[str] = []

    class _CaptchaPopup:
        url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=1"

        def run_cdp(self, cmd: str):
            cdp_cmds.append(cmd)

        def run_js(self, script: str):
            if "document.body.innerText" in script:
                return "Confirm you're not a robot"
            return ""

    popup = _CaptchaPopup()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [popup])
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: s.url)
    monkeypatch.setattr(payments_ops, "_find_frame", lambda *a, **kw: None)

    with pytest.raises(PaymentsProtocolError, match="reCAPTCHA"):
        payments_ops._authenticate_until(
            object(), "pwd", "", timeout=65, frame_pattern="/wipeout?"
        )
    assert cdp_cmds == ["Page.bringToFront"]


def test_click_text_falls_back_to_js_when_real_click_returns_false():
    """DrissionPage ele.click() 返回 False 时必须继续走 JS 点击兜底，而不是误报成功。"""
    events: list[str] = []

    class _FailingBtn:
        def click(self):
            events.append("real_click_false")
            return False

    class _Surface:
        def run_js(self, script: str):
            if "data-accops-click-target" in script and "markOnly" in script:
                events.append("mark")
                return True
            if "document.querySelector('[data-accops-click-target=\"1\"]')" in script:
                events.append("js_fallback")
                return True
            return False

        def ele(self, selector: str, timeout: float = 0):
            return _FailingBtn()

    assert payments_ops._click_text(_Surface(), "Close payments profile") is True
    assert events == ["mark", "real_click_false", "js_fallback"]


def test_close_old_profile_retries_once_when_waiting_modal_has_no_popup(monkeypatch):
    """首次点击后若无活动弹窗且未出 wipeout，自动刷新重试一次；第二次成功则正常返回。"""
    auth_calls = {"count": 0}
    nav_calls = {"count": 0}

    class _WipeoutFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout?submit=1"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            return _FakeResp()

    def fake_auth(*a, **kw):
        auth_calls["count"] += 1
        return None if auth_calls["count"] == 1 else _WipeoutFrame()

    monkeypatch.setattr(
        payments_ops,
        "_navigate_payments_wrapper",
        lambda *a, **kw: nav_calls.__setitem__("count", nav_calls["count"] + 1) or "0",
    )
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_authenticate_until", fake_auth)
    monkeypatch.setattr(payments_ops, "_has_open_accounts_tab", lambda page: False)
    monkeypatch.setattr(payments_ops, "_sleep_cancellable", lambda *a, **kw: True)
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {"status": "ready", "has_google_ads": False, "services": [], "non_ads_services": []},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit",
            body="s7e_1=ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda page: _FakeAPI())
    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))

    authuser, status = payments_ops._close_old_profile(object(), "pwd", "", authuser="0")
    assert authuser == "0"
    assert status == 200
    assert auth_calls["count"] == 2
    assert nav_calls["count"] == 2


def test_click_auth_continue_clicks_signin_window_modal_next_with_rotate_cookies_iframe(monkeypatch):
    """Settings 弹窗带 Next 时必须点击；页面内嵌 RotateCookiesPage 辅助 iframe 不得干扰或误报。"""
    events: list[str] = []

    class _RotateCookiesFrame:
        url = (
            "https://accounts.google.com/RotateCookiesPage"
            "?origin=https%3A%2F%2Fpayments.google.com"
        )
        is_frame = True

        def run_js(self, script: str):
            return ""

    class _NextButton:
        def __init__(self, tab):
            self.tab = tab

        def click(self):
            events.append("modal_next")
            self.tab.state = "waiting"

    class _SettingsModalTab:
        url = "https://payments.google.com/gp/w/home/settings?hl=en"

        def __init__(self):
            self.state = "intro"

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                if self.state == "intro":
                    return (
                        "Verify it’s you\n"
                        "To continue, please verify it’s you. A new window will appear for you to sign in. "
                        "You may need to turn off any pop-up blockers to see the new sign-in window.\n"
                        "Cancel verification\nNext"
                    )
                return (
                    "Verify it’s you\n"
                    "Please verify it’s you in the new sign-in window. If you don’t want to verify now, "
                    "you can cancel verification.\nCancel verification"
                )
            if "data-accops-signin-next" in script:
                return self.state == "intro"
            return False

        def ele(self, selector: str, timeout: float = 0):
            if "data-accops-signin-next" in selector and self.state == "intro":
                return _NextButton(self)
            return None

    tab = _SettingsModalTab()
    helper = _RotateCookiesFrame()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [tab, helper])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: getattr(surface, "url", ""))

    assert payments_ops._is_accounts_google_auth_url(helper.url.casefold()) is False
    assert payments_ops._has_open_accounts_tab(object()) is False
    assert payments_ops._is_signin_window_waiting_modal(tab) is False
    assert "RotateCookiesPage" not in payments_ops._describe_reauth_state(object())
    assert "Verify it's you" in payments_ops._describe_reauth_state(object())

    assert payments_ops._click_auth_continue(object()) is True
    assert events == ["modal_next"]
    assert tab.state == "waiting"
    assert payments_ops._is_signin_window_waiting_modal(tab) is True

    # 点击后弹窗进入等待态，不能重复点击，也不能误点 Cancel verification。
    assert payments_ops._click_auth_continue(object()) is False
    assert events == ["modal_next"]
    assert payments_ops._describe_reauth_state(object()) == (
        "Settings 仍停留在『请在新登录窗口中验证』提示框，但未检测到活动登录弹窗"
    )


def test_authenticate_until_clicks_signin_modal_next_then_enters_password(monkeypatch):
    """完整重验证链路：点击 Settings 弹窗 Next -> 新窗口输入密码 -> 出现 wipeout iframe。"""
    events: list[str] = []

    class _WipeoutFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""

    class _RotateCookiesFrame:
        url = "https://accounts.google.com/RotateCookiesPage?origin=https%3A%2F%2Fpayments.google.com"
        is_frame = True

        def run_js(self, script: str):
            return ""

    class _PopupTab:
        url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=pay1"

        def run_cdp(self, cmd: str):
            events.append(f"cdp:{cmd}")

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                return "Enter your password"
            if "has_visible" in script:
                return {"has_visible": True}
            return False

        def ele(self, selector: str, timeout: float = 0):
            if 'input[type="password"]' in selector:
                return self
            return None

        def get_frames(self, timeout: float = 0):
            return []

    class _ModalNextButton:
        def __init__(self, page):
            self.page = page

        def click(self):
            events.append("modal_next")
            self.page.modal_state = "waiting"
            self.page.popup_open = True

    class _CloseFlowPage:
        url = "https://payments.google.com/gp/w/home/settings?hl=en"

        def __init__(self):
            self.modal_state = "intro"
            self.popup_open = False
            self.password_entered = False
            self.popup = _PopupTab()
            self.rotate = _RotateCookiesFrame()
            self.wipeout = _WipeoutFrame()

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                if self.modal_state == "intro":
                    return (
                        "Verify it’s you\n"
                        "To continue, please verify it’s you. A new window will appear for you to sign in. "
                        "You may need to turn off any pop-up blockers to see the new sign-in window.\n"
                        "Cancel verification\nNext"
                    )
                return (
                    "Verify it’s you\n"
                    "Please verify it’s you in the new sign-in window. "
                    "If you don’t want to verify now, you can cancel verification.\n"
                    "Cancel verification"
                )
            if "data-accops-signin-next" in script:
                return self.modal_state == "intro"
            return False

        def ele(self, selector: str, timeout: float = 0):
            if "data-accops-signin-next" in selector and self.modal_state == "intro":
                return _ModalNextButton(self)
            return None

        def get_tabs(self):
            tabs = [self]
            if self.popup_open:
                tabs.append(self.popup)
            return tabs

        def get_frames(self, timeout: float = 0):
            return [self.rotate]

    page = _CloseFlowPage()
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: getattr(surface, "url", ""))
    monkeypatch.setattr(payments_ops.time, "sleep", lambda *args, **kwargs: None)

    def fake_enter_password(surface, pwd, timeout=3):
        events.append("password")
        page.password_entered = True
        return True

    monkeypatch.setattr(payments_ops, "enter_password", fake_enter_password)
    monkeypatch.setattr(
        payments_ops,
        "_wait_after_auth_submit",
        lambda p, **kwargs: page.wipeout if page.password_entered else None,
    )

    frame = payments_ops._authenticate_until(
        page, "secret", "", timeout=5, frame_pattern="/wipeout?"
    )
    assert frame is page.wipeout
    assert events == ["modal_next", "cdp:Page.bringToFront", "password"]


def test_click_auth_continue_waits_when_top_level_accounts_tab_is_loading(monkeypatch):
    """已有顶层 accounts.google.com 窗口正在跳转时，不应重复点击 Settings 弹窗 Next。"""
    events: list[str] = []

    class _LoadingPopup:
        url = "https://accounts.google.com/RotateCookiesPage?origin=https%3A%2F%2Fpayments.google.com"

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "loading"
            if "document.body ? document.body.innerText" in script:
                return ""
            return False

    class _SettingsModal:
        url = "https://payments.google.com/gp/w/home/settings?hl=en"

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                return (
                    "Verify it’s you\n"
                    "To continue, please verify it’s you. A new window will appear for you to sign in. "
                    "You may need to turn off any pop-up blockers to see the new sign-in window.\n"
                    "Cancel verification\nNext"
                )
            return "data-accops-signin-next" in script

        def ele(self, selector: str, timeout: float = 0):
            events.append("unexpected_click")
            return None

    settings = _SettingsModal()
    popup = _LoadingPopup()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [settings, popup])
    monkeypatch.setattr(payments_ops, "safe_url", lambda surface: getattr(surface, "url", ""))

    assert payments_ops._has_actionable_signin_window_modal(object()) is False
    assert payments_ops._click_auth_continue(object()) is False
    assert events == []


def test_surfaces_skips_accounts_tab_frames_and_deduplicates_main_tab(monkeypatch):
    """扫描 surface 时不得对 accounts.google.com 弹窗调用 get_frames（避免 CDP 附着 reCAPTCHA iframe）。"""
    calls: list[str] = []

    class _SettingsFrame:
        url = "https://payments.google.com/payments/u/0/embedded_settings?profile"
        is_frame = True
        tab_id = "tab-main"

    class _AccountsPopup:
        url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=abc"
        tab_id = "tab-auth"

        def get_frames(self, timeout: float = 0):
            calls.append("accounts_get_frames")
            raise AssertionError("不得调用 accounts.google.com 标签页的 get_frames")

    settings_frame = _SettingsFrame()
    popup = _AccountsPopup()

    class _MainWrapper:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def get_frames(self, timeout: float = 0):
            calls.append("main_wrapper_get_frames")
            return [settings_frame]

    class _MainPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def get_tabs(self):
            return [_MainWrapper(), popup]

        def get_frames(self, timeout: float = 0):
            calls.append("main_page_get_frames")
            return [settings_frame]

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    surfaces = payments_ops._surfaces(_MainPage())

    assert popup in surfaces
    assert settings_frame in surfaces
    assert "accounts_get_frames" not in calls
    assert len(calls) == 1


def test_resume_change_country_preserves_close_profile_popup_without_reload(monkeypatch):
    """过完 reCAPTCHA 停在弹窗密码页后点「继续改美区」，绝不刷新 Settings 主页，直接填密码出 wipeout。"""
    events: list[str] = []

    class _SettingsFrame:
        url = "https://payments.google.com/payments/u/0/embedded_settings?profile"
        is_frame = True

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "PAYMENTS PROFILE ID 1234-5678-9012 COUNTRY/REGION United Kingdom (GB)"
            return None

    class _WipeoutFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""
        is_frame = True

    class _PwdPopup:
        url = (
            "https://accounts.google.com/v3/signin/challenge/pwd"
            "?TL=abc&authuser=0&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Fu%2F0%2Fhome%2Fsettings"
        )
        tab_id = "tab-auth"

        def run_cdp(self, cmd: str):
            events.append(f"cdp:{cmd}")

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                return "Enter your password"
            if "has_visible" in script:
                return {"has_visible": True}
            return False

        def ele(self, selector: str, timeout: float = 0):
            if 'input[type="password"]' in selector:
                return self
            return None

    class _MainSettingsPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def __init__(self):
            self.settings_frame = _SettingsFrame()
            self.wipeout_frame = _WipeoutFrame()
            self.popup = _PwdPopup()
            self.popup_open = True
            self.wipeout_open = False

        def run_js(self, script: str):
            if script.strip() == "return document.readyState":
                return "complete"
            if "document.body ? document.body.innerText" in script:
                return (
                    "Verify it’s you\n"
                    "Please verify it’s you in the new sign-in window. "
                    "If you don’t want to verify now, you can cancel verification.\n"
                    "Cancel verification"
                )
            return False

        def get_tabs(self):
            return [self, self.popup] if self.popup_open else [self]

        def get_frames(self, timeout: float = 0):
            frames = [self.settings_frame]
            if self.wipeout_open:
                frames.append(self.wipeout_frame)
            return frames

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout?submit=1"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            events.append("replay_wipeout")
            return _FakeResp()

    page = _MainSettingsPage()

    def forbid_settings_reload(*args, **kwargs):
        events.append("unexpected_settings_reload")
        raise AssertionError("活跃关闭弹窗续跑期间不得刷新 Settings 主页")

    def forbid_reclick_close(*args, **kwargs):
        events.append("unexpected_reclick_close")
        raise AssertionError("活跃关闭弹窗续跑期间不得重复点击 Close payments profile")

    def fake_enter_password(surface, pwd, timeout=3):
        assert surface is page.popup
        events.append("password_submitted_in_popup")
        page.popup_open = False
        page.wipeout_open = True
        return True

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    monkeypatch.setattr(payments_ops, "safe_navigate", forbid_settings_reload)
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", forbid_reclick_close)
    monkeypatch.setattr(payments_ops, "enter_password", fake_enter_password)
    monkeypatch.setattr(payments_ops.time, "sleep", lambda _s: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {"status": "ready", "has_google_ads": False, "services": [], "non_ads_services": []},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit",
            body="s7e_1=ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda p: _FakeAPI())
    monkeypatch.setattr(
        payments_ops,
        "_save_credit_card",
        lambda *a, **kw: (
            SaveInstrumentResult(
                accepted=True,
                payment_method_rejected=False,
                provider_error_code="",
                message="ok",
            ),
            "0",
            True,
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *a, **kw: (
            PaymentsSettingsSnapshot(
                country_code="US",
                country_name="United States",
                profile_id="9999-8888-7777",
                raw_text="1 Main Street Jersey City 07310 United States",
            ),
            "0",
        ),
    )
    monkeypatch.setattr(payments_ops, "_record_result", lambda *a, **kw: None)

    res = payments_ops.change_payments_country_sync(
        page, CONFIG, "secret-pwd", target_country="US", email="user@gmail.com"
    )
    assert res.success is True
    assert res.extra["previous_country"] == "GB"
    assert res.extra["country"] == "US"
    assert "password_submitted_in_popup" in events
    assert "replay_wipeout" in events
    assert "unexpected_settings_reload" not in events
    assert "unexpected_reclick_close" not in events


def test_resume_change_country_with_popup_still_on_recaptcha_fast_fails_without_reload(monkeypatch):
    """弹窗仍停留在 reCAPTCHA 时点「继续改美区」应立即置顶弹窗并报错，绝不刷新破坏主页面。"""
    cdp_cmds: list[str] = []

    class _RecaptchaPopup:
        url = (
            "https://accounts.google.com/v3/signin/challenge/recaptcha"
            "?TL=abc&authuser=0&continue=https%3A%2F%2Fpayments.google.com%2F"
        )
        tab_id = "tab-auth"

        def run_cdp(self, cmd: str):
            cdp_cmds.append(cmd)

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "Confirm you're not a robot"
            return ""

    class _MainSettingsPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def __init__(self):
            self.popup = _RecaptchaPopup()

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "Verify it’s you\nPlease verify it’s you in the new sign-in window.\nCancel verification"
            return False

        def get_tabs(self):
            return [self, self.popup]

        def get_frames(self, timeout: float = 0):
            return []

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    monkeypatch.setattr(
        payments_ops,
        "safe_navigate",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("reCAPTCHA 未完成时不得刷新主页")),
    )
    monkeypatch.setattr(payments_ops, "_record_result", lambda *a, **kw: None)

    res = payments_ops.change_payments_country_sync(
        _MainSettingsPage(), CONFIG, "secret-pwd", target_country="US", email="user@gmail.com"
    )
    assert res.success is False
    assert res.error_code == payments_ops.ErrorCode.CAPTCHA_REQUIRED
    assert res.extra["resume_action"] == "payments-country"
    assert res.extra["current_url"] == "https://accounts.google.com/v3/signin/challenge/recaptcha"
    assert cdp_cmds == ["Page.bringToFront"]


def test_resume_change_country_continues_directly_when_wipeout_frame_already_open(monkeypatch):
    """用户在 noVNC 完整过完验证且 wipeout iframe 已打开时，点击「继续改美区」直接提交关闭，不刷新重来。"""
    events: list[str] = []

    class _WipeoutFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""
        is_frame = True

    class _Page:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def __init__(self):
            self.wipeout = _WipeoutFrame()

        def get_tabs(self):
            return [self]

        def get_frames(self, timeout: float = 0):
            return [self.wipeout]

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout?submit=1"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            events.append("replay_wipeout")
            return _FakeResp()

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    monkeypatch.setattr(
        payments_ops,
        "safe_navigate",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("wipeout 已打开时不得刷新页面")),
    )
    monkeypatch.setattr(
        payments_ops,
        "_wait_and_click_close_profile_link",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("wipeout 已打开时不得重点关闭链接")),
    )
    monkeypatch.setattr(
        payments_ops,
        "_authenticate_until",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("wipeout 已打开时不得重复进入重验证")),
    )
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {"status": "ready", "has_google_ads": False, "services": [], "non_ads_services": []},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit",
            body="s7e_1=ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda p: _FakeAPI())
    monkeypatch.setattr(
        payments_ops,
        "_save_credit_card",
        lambda *a, **kw: (
            SaveInstrumentResult(
                accepted=True,
                payment_method_rejected=False,
                provider_error_code="",
                message="ok",
            ),
            "0",
            True,
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *a, **kw: (
            PaymentsSettingsSnapshot(
                country_code="US",
                country_name="United States",
                profile_id="4444-5555-6666",
                raw_text="1 Main Street Jersey City 07310 United States",
            ),
            "0",
        ),
    )
    monkeypatch.setattr(payments_ops, "_record_result", lambda *a, **kw: None)

    res = payments_ops.change_payments_country_sync(
        _Page(), CONFIG, "secret-pwd", target_country="US", email="user@gmail.com"
    )
    assert res.success is True
    assert res.extra["country"] == "US"
    assert events == ["replay_wipeout"]


def test_close_old_profile_cleans_orphaned_accounts_tab_when_no_waiting_modal(monkeypatch):
    """主页面处于普通 Settings（无等待弹窗）却残留旧 accounts 弹窗时，先清理陈旧弹窗再发起新一轮关闭。"""
    closed_tabs: list[str] = []

    class _OrphanPopup:
        url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=stale"
        tab_id = "tab-stale"

        def close(self):
            closed_tabs.append(self.tab_id)

    class _WipeoutFrame:
        url = "https://payments.google.com/payments/u/0/wipeout?hl=en"
        html = ""
        is_frame = True

    class _MainPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def __init__(self):
            self.orphan = _OrphanPopup()

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "Settings Country/Region United Kingdom"
            return False

        def get_tabs(self):
            return [self] if closed_tabs else [self, self.orphan]

        def get_frames(self, timeout: float = 0):
            return []

    class _FakeResp:
        url = "https://payments.google.com/payments/u/0/wipeout?submit=1"
        status_code = 200

    class _FakeAPI:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def replay(self, captured, *, referer: str):
            return _FakeResp()

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    monkeypatch.setattr(payments_ops, "_wait_and_click_close_profile_link", lambda *a, **kw: "clicked")
    monkeypatch.setattr(payments_ops, "_sleep_cancellable", lambda *a, **kw: True)
    monkeypatch.setattr(payments_ops, "_authenticate_until", lambda *a, **kw: _WipeoutFrame())
    monkeypatch.setattr(
        payments_ops,
        "_wait_wipeout_state",
        lambda *a, **kw: {"status": "ready", "has_google_ads": False, "services": [], "non_ads_services": []},
    )
    monkeypatch.setattr(payments_ops, "_choose_wipeout_reason", lambda frame: None)
    monkeypatch.setattr(
        payments_ops,
        "_wait_capture",
        lambda *a, **kw: CapturedRequest(
            url="https://payments.google.com/payments/u/0/wipeout/submit",
            body="s7e_1=ok",
        ),
    )
    monkeypatch.setattr(payments_ops, "_payments_api", lambda p: _FakeAPI())

    authuser, status_code = payments_ops._close_old_profile(_MainPage(), "pwd", "", authuser="0")
    assert closed_tabs == ["tab-stale"]
    assert authuser == "0"
    assert status_code == 200


def test_is_active_payments_reauth_url_covers_all_challenges_and_accountchooser():
    assert payments_ops._is_active_payments_reauth_url(
        "https://accounts.google.com/v3/signin/challenge/dp?TL=1&continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Fhome%2Fsettings"
    ) is True
    assert payments_ops._is_active_payments_reauth_url(
        "https://accounts.google.com/v3/signin/challenge/sms?TL=1&rart=xyz"
    ) is True
    assert payments_ops._is_active_payments_reauth_url(
        "https://accounts.google.com/AccountChooser?continue=https%3A%2F%2Fpayments.google.com%2Fgp%2Fw%2Fhome%2Fsettings"
    ) is True
    assert payments_ops._is_active_payments_reauth_url(
        "https://accounts.google.com/ServiceLogin"
    ) is False


def test_cancel_google_ads_accounts_keeps_tab_open_on_recaptcha(monkeypatch):
    """Google Ads 撤销触发 reCAPTCHA 时必须保留该标签页并置顶，不能在 finally 中关闭。"""
    events: list[str] = []

    class _AdsTab:
        url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=ads"

        def run_cdp(self, cmd: str):
            events.append(f"cdp:{cmd}")

        def close(self):
            events.append("closed")

    class _Page:
        def new_tab(self):
            return _AdsTab()

    monkeypatch.setattr(payments_ops, "safe_navigate", lambda *a, **kw: True)
    monkeypatch.setattr(
        payments_ops,
        "_cancel_single_google_ads_account",
        lambda *a, **kw: (_ for _ in ()).throw(
            payments_ops.PaymentsManualVerificationError("Google Ads 触发人机验证")
        ),
    )

    with pytest.raises(payments_ops.PaymentsManualVerificationError):
        payments_ops._cancel_google_ads_accounts(_Page(), "pwd", "", authuser="0")

    assert "cdp:Page.bringToFront" in events
    assert "closed" not in events


def test_detect_active_close_profile_context_supports_localized_modal_without_continue_param(monkeypatch):
    """非英文弹窗文案且 Google 弹窗跳转后省略 continue=payments 参数时，仍能识别为活跃 popup_reauth。"""
    class _PwdPopupNoContinue:
        url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=only-token&cid=2"
        tab_id = "tab-pwd"

    class _LocalizedSettingsPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=ja"
        tab_id = "tab-main"

        def __init__(self):
            self.popup = _PwdPopupNoContinue()

        def get_tabs(self):
            return [self, self.popup]

        def get_frames(self, timeout: float = 0):
            return []

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "本人確認を完了してください"
            return '[role="dialog"], [aria-modal="true"]' in script

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))
    assert payments_ops._detect_active_close_profile_context(_LocalizedSettingsPage()) == "popup_reauth"


def test_change_country_cleans_orphaned_recaptcha_popup_before_settings_snapshot(monkeypatch):
    """Settings 主页已无等待弹窗但残留陈旧 reCAPTCHA 弹窗时，先清理残留弹窗再读取 Settings，避免误报人机验证。"""
    closed_tabs: list[str] = []

    class _ZombieRecaptchaTab:
        url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=zombie"
        tab_id = "tab-zombie"

        def close(self):
            closed_tabs.append(self.tab_id)

    class _SettingsPage:
        url = "https://payments.google.com/gp/w/u/0/home/settings?hl=en"
        tab_id = "tab-main"

        def __init__(self):
            self.zombie = _ZombieRecaptchaTab()

        def get_tabs(self):
            return [self] if self.zombie.tab_id in closed_tabs else [self, self.zombie]

        def get_frames(self, timeout: float = 0):
            return []

        def run_js(self, script: str):
            if "document.body ? document.body.innerText" in script:
                return "Settings Country/Region United States (US)"
            return False

    monkeypatch.setattr(payments_ops, "safe_url", lambda s: getattr(s, "url", ""))

    def fake_settings_snapshot(page, *args, **kwargs):
        assert closed_tabs == ["tab-zombie"]
        return (
            PaymentsSettingsSnapshot(
                country_code="US",
                country_name="United States",
                profile_id="1111-2222-3333",
                raw_text="1 Main Street Jersey City 07310 United States",
            ),
            "0",
        )

    monkeypatch.setattr(payments_ops, "_settings_snapshot_for", fake_settings_snapshot)
    monkeypatch.setattr(payments_ops, "_record_result", lambda *a, **kw: None)

    res = payments_ops.change_payments_country_sync(
        _SettingsPage(), CONFIG, "secret-pwd", target_country="US", email="user@gmail.com"
    )
    assert res.success is True
    assert res.step == "already_target"
    assert closed_tabs == ["tab-zombie"]


def _settings_with_profile() -> PaymentsSettingsSnapshot:
    return PaymentsSettingsSnapshot(
        country_code="US",
        country_name="United States",
        profile_id="1111-2222-3333",
        raw_text="Country/Region United States (US) Payments profile ID 1111-2222-3333",
    )


def _settings_without_profile() -> PaymentsSettingsSnapshot:
    return PaymentsSettingsSnapshot(raw_text="No payments profile")


def test_close_payments_profile_success_without_card_or_billing_flow(monkeypatch):
    snapshots = iter([_settings_with_profile(), _settings_without_profile()])
    close_calls: list[dict] = []
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (next(snapshots), "0"),
    )

    def fake_close(*args, **kwargs):
        close_calls.append(kwargs)
        return "0", 200

    monkeypatch.setattr(payments_ops, "_close_old_profile", fake_close)
    monkeypatch.setattr(
        payments_ops,
        "_save_credit_card",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("关闭支付资料不得填写或提交银行卡")
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_open_instrument_manager",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("关闭支付资料不得进入银行卡管理页")
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_ensure_us_country",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("关闭支付资料不得切换国家")
        ),
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(
        object(),
        "secret-pwd",
        account_id=18,
        email="close@example.com",
    )

    assert result.success is True
    assert result.step == "verified"
    assert result.extra["profile_closed"] is True
    assert result.extra["previous_country"] == "US"
    assert result.extra["previous_profile_id"] == "1111-2222-3333"
    assert len(close_calls) == 1
    assert close_calls[0]["task_label"] == "关闭支付资料"
    assert close_calls[0]["resume_label"] == "继续关闭支付资料"
    assert recorded == [18]


def test_close_payments_profile_is_idempotent_when_already_closed(monkeypatch):
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_settings_without_profile(), "0"),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("已经无支付资料时不得再次点击关闭")
        ),
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=9)

    assert result.success is True
    assert result.step == "already_closed"
    assert result.extra["profile_closed"] is True
    assert result.extra["noop"] is True
    assert recorded == [9]


def test_close_payments_profile_requires_final_settings_without_profile(monkeypatch):
    snapshot_calls = 0
    recorded: list[int | None] = []

    def fake_settings(*args, **kwargs):
        nonlocal snapshot_calls
        snapshot_calls += 1
        return _settings_with_profile(), "0"

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(payments_ops, "_settings_snapshot_for", fake_settings)
    monkeypatch.setattr(payments_ops, "_close_old_profile", lambda *args, **kwargs: ("0", 200))
    monkeypatch.setattr(payments_ops, "_sleep_cancellable", lambda *args, **kwargs: True)
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=12)

    assert result.success is False
    assert result.step == "verify_failed"
    assert result.extra["profile_closed"] is False
    assert snapshot_calls == 4  # 初始检查 + 3 次复核
    assert recorded == []


def test_close_payments_profile_retries_settings_until_close_is_visible(monkeypatch):
    snapshots = iter(
        [
            _settings_with_profile(),
            _settings_with_profile(),
            _settings_without_profile(),
        ]
    )
    sleeps: list[float] = []
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (next(snapshots), "0"),
    )
    monkeypatch.setattr(payments_ops, "_close_old_profile", lambda *args, **kwargs: ("0", 200))
    monkeypatch.setattr(
        payments_ops,
        "_sleep_cancellable",
        lambda seconds, *args, **kwargs: sleeps.append(seconds) or True,
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=13)

    assert result.success is True
    assert result.step == "verified"
    assert sleeps == [2.0]
    assert recorded == [13]


def test_close_payments_profile_login_failure_keeps_manual_resume_action(monkeypatch):
    detections = iter([None, None])
    login_calls: list[tuple] = []

    monkeypatch.setattr(
        payments_ops,
        "_detect_active_close_profile_context",
        lambda _page: next(detections),
    )
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: False)

    def fake_login(page, email, pwd, totp_secret, recovery_email, **kwargs):
        login_calls.append((email, pwd, totp_secret, recovery_email, kwargs))
        return SimpleNamespace(
            success=False,
            reason="请完成人机验证",
            error_code="captcha_required",
            step="login",
            url="https://accounts.google.com/v3/signin/challenge/recaptcha",
            needs_manual=True,
        )

    monkeypatch.setattr(payments_ops, "login_with_detail", fake_login)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("登录未完成时不得继续读取 Payments Settings")
        ),
    )

    result = payments_ops.close_payments_profile_sync(
        object(),
        "secret-pwd",
        account_id=14,
        email="locked@example.com",
    )

    assert result.success is False
    assert result.error_code == payments_ops.ErrorCode.CAPTCHA_REQUIRED
    assert result.extra["needs_manual"] is True
    assert result.extra["resume_action"] == "payments-close-profile"
    assert login_calls[0][0] == "locked@example.com"


def test_close_payments_profile_continues_after_cold_login_succeeds(monkeypatch):
    detections = iter([None, None])
    login_calls: list[tuple] = []
    recorded: list[int | None] = []

    monkeypatch.setattr(
        payments_ops,
        "_detect_active_close_profile_context",
        lambda _page: next(detections),
    )
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: False)

    def fake_login(page, email, pwd, totp_secret, recovery_email, **kwargs):
        login_calls.append((email, pwd, totp_secret, recovery_email))
        return SimpleNamespace(
            success=True,
            reason="登录成功",
            error_code="",
            step="login",
            url="https://payments.google.com/gp/w/home/settings",
            needs_manual=False,
        )

    monkeypatch.setattr(payments_ops, "login_with_detail", fake_login)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_settings_without_profile(), "0"),
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(
        object(),
        "secret-pwd",
        totp_secret="JBSWY3DPEHPK3PXP",
        recovery_email="recovery@example.com",
        account_id=15,
        email="cold@example.com",
    )

    assert result.success is True
    assert result.step == "already_closed"
    assert login_calls == [("cold@example.com", "secret-pwd", "JBSWY3DPEHPK3PXP", "recovery@example.com")]
    assert recorded == [15]


def test_close_payments_profile_reuses_existing_wipeout_without_settings_navigation(monkeypatch):
    events: list[str] = []

    monkeypatch.setattr(
        payments_ops,
        "_detect_active_close_profile_context",
        lambda _page: "wipeout",
    )
    monkeypatch.setattr(
        payments_ops,
        "login_with_detail",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("已有 wipeout 现场时不得重新登录")
        ),
    )
    monkeypatch.setattr(
        payments_ops,
        "_read_existing_settings_snapshot",
        lambda *args, **kwargs: (None, "0"),
    )

    def fake_close(*args, **kwargs):
        events.append("close")
        return "0", 200

    def fake_settings(*args, **kwargs):
        events.append("verify")
        return _settings_without_profile(), "0"

    monkeypatch.setattr(payments_ops, "_close_old_profile", fake_close)
    monkeypatch.setattr(payments_ops, "_settings_snapshot_for", fake_settings)
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", lambda *args: None)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd")

    assert result.success is True
    assert events == ["close", "verify"]


def test_close_payments_profile_preserves_popup_recaptcha_context(monkeypatch):
    monkeypatch.setattr(
        payments_ops,
        "_detect_active_close_profile_context",
        lambda _page: "popup_reauth",
    )
    monkeypatch.setattr(
        payments_ops,
        "_detect_reauth_blocker",
        lambda *args, **kwargs: ("captcha", "请先完成 reCAPTCHA"),
    )
    monkeypatch.setattr(payments_ops, "_first_auth_display_url", lambda _page: "https://accounts.google.com/v3/signin/challenge/recaptcha")
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            AssertionError("活跃重验证弹窗不得被 Settings 导航覆盖")
        ),
    )

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd")

    assert result.success is False
    assert result.error_code == payments_ops.ErrorCode.CAPTCHA_REQUIRED
    assert result.extra["needs_manual"] is True
    assert result.extra["resume_action"] == "payments-close-profile"


def test_close_payments_profile_protocol_blocker_does_not_mark_closed(monkeypatch):
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_settings_with_profile(), "0"),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            PaymentsProtocolError("被有效订阅拦截")
        ),
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=17)

    assert result.success is False
    assert result.step == "protocol"
    assert "有效订阅" in result.message
    assert recorded == []


def test_close_payments_profile_cancellation_propagates_without_state_write(monkeypatch):
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_settings_with_profile(), "0"),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: (_ for _ in ()).throw(payments_ops.CancelledError("取消")),
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    with pytest.raises(payments_ops.CancelledError):
        payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=16)

    assert recorded == []


def test_record_close_profile_result_writes_profile_and_account_region_atomically(monkeypatch):
    calls: list[tuple] = []
    closed_at = object()

    monkeypatch.setattr(
        payments_ops,
        "mark_payment_profile_closed",
        lambda account_id, closed_at=None: calls.append(
            (account_id, closed_at)
        )
        or True,
    )

    payments_ops._record_close_profile_result(88, closed_at=closed_at)

    assert calls == [(88, closed_at)]


def test_close_payments_profile_reports_local_state_sync_failure(monkeypatch):
    snapshots = iter([_settings_with_profile(), _settings_without_profile()])

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (next(snapshots), "0"),
    )
    monkeypatch.setattr(payments_ops, "_close_old_profile", lambda *args, **kwargs: ("0", 200))
    monkeypatch.setattr(
        payments_ops,
        "_record_close_profile_result",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("database unavailable")),
    )

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=19)

    assert result.success is False
    assert result.step == "state_sync_failed"
    assert result.extra["profile_closed"] is True
    assert result.extra["remote_closed"] is True
    assert result.extra["local_state_synced"] is False
    assert "database unavailable" in result.message


def _settings_with_profile_id(profile_id: str, country_code: str = "US") -> PaymentsSettingsSnapshot:
    return PaymentsSettingsSnapshot(
        country_code=country_code,
        country_name="United States" if country_code == "US" else "United Kingdom",
        profile_id=profile_id,
        raw_text=f"Country/Region United States ({country_code}) Payments profile ID {profile_id}",
    )


def test_close_payments_profile_loops_until_no_payments_profile_left(monkeypatch):
    """一个账号绑定多个 Payments profile：关掉一个后还要继续关下一个，直到 Settings 无资料。"""
    snapshots = iter(
        [
            _settings_with_profile_id("1111-2222-3333"),
            _settings_with_profile_id("4444-5555-6666"),
            _settings_without_profile(),
        ]
    )
    close_calls: list[dict] = []
    recorded: list[int | None] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (next(snapshots), "0"),
    )

    def fake_close(*args, **kwargs):
        close_calls.append(kwargs)
        return "0", 200

    monkeypatch.setattr(payments_ops, "_close_old_profile", fake_close)
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", recorded.append)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=21)

    assert result.success is True
    assert result.step == "verified"
    assert result.extra["profile_closed"] is True
    assert result.extra["closed_profile_count"] == 2
    assert result.extra["closed_profile_ids"] == ["1111-2222-3333", "4444-5555-6666"]
    assert result.extra["previous_profile_id"] == "1111-2222-3333"
    assert "共 2 个" in result.message
    assert len(close_calls) == 2
    assert recorded == [21]


def test_close_payments_profile_continues_after_verify_catches_next_profile(monkeypatch):
    """第一次关闭后复核时若 Settings 已切成另一个 profile，视为本个已关并继续。"""
    next_profile = _settings_with_profile_id("7777-8888-9999", country_code="GB")
    snapshots = iter([_settings_with_profile(), next_profile, _settings_without_profile()])
    close_calls: list[dict] = []

    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (next(snapshots), "0"),
    )
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: (close_calls.append(kwargs), ("0", 200))[1],
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", lambda *args: None)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=22)

    assert result.success is True
    assert result.extra["closed_profile_ids"] == ["1111-2222-3333", "7777-8888-9999"]
    assert len(close_calls) == 2


def test_close_payments_profile_stops_at_round_limit(monkeypatch):
    """异常情况下（每次复核都换出一个新 profile）不会无限循环。"""
    counter = {"value": 0}

    def make_snapshot(*args, **kwargs):
        counter["value"] += 1
        return _settings_with_profile_id(f"1000-0000-000{counter['value']}"), "0"

    close_calls: list[dict] = []
    monkeypatch.setattr(payments_ops, "_CLOSE_PROFILE_MAX_ROUNDS", 2)
    monkeypatch.setattr(payments_ops, "_detect_active_close_profile_context", lambda _page: None)
    monkeypatch.setattr(payments_ops, "_is_on_payments_settings", lambda _page: False)
    monkeypatch.setattr(payments_ops, "_has_payments_work_surface", lambda _page: True)
    monkeypatch.setattr(payments_ops, "_settings_snapshot_for", make_snapshot)
    monkeypatch.setattr(
        payments_ops,
        "_close_old_profile",
        lambda *args, **kwargs: (close_calls.append(kwargs), ("0", 200))[1],
    )
    monkeypatch.setattr(payments_ops, "_record_close_profile_result", lambda *args: None)

    result = payments_ops.close_payments_profile_sync(object(), "secret-pwd", account_id=23)

    assert result.success is False
    assert result.step == "round_limit"
    assert result.extra["closed_profile_count"] == 2
    assert len(close_calls) == 2


def test_no_profile_landing_recognizes_add_payment_method_signup_page(monkeypatch):
    """全部支付资料关掉后会落到 /gp/w/home/signup 的「Add a payment method」画面。"""

    class FakeSurface:
        url = "https://payments.google.com/gp/w/home/signup?scid=1272242839190945"

        def run_js(self, script):
            return (
                "Google payments center\nAdd a payment method\n"
                "Enjoy fast and secure payments at Google and beyond\n"
            )

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [FakeSurface()])

    assert payments_ops._is_no_profile_landing(object()) is True


def test_no_profile_landing_rejects_normal_settings_page(monkeypatch):
    class FakeSurface:
        url = "https://payments.google.com/gp/w/home/settings"

        def run_js(self, script):
            return "Payments profile ID 1111-2222-3333 Country/Region United States (US)"

    monkeypatch.setattr(payments_ops, "_surfaces", lambda page: [FakeSurface()])

    assert payments_ops._is_no_profile_landing(object()) is False
