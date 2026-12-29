"""自动流程卡住时的 DOM 补填表单：识别、停顿门控、提交与敏感值回归。"""
from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from contextlib import contextmanager
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient
from websockets.sync.client import connect

from app import app
from deps import verify_token
from routers import browser as browser_router
from services import guide_form, page_inspector
from services.guide_form import (
    _INSPECT_DOM_JS,
    _SUBMIT_FORM_JS,
    GuideFormError,
    _evaluate_expression,
    analyze_form_snapshot,
    inspect_guide_form,
    reset_guide_form_runtime_for_tests,
    submit_guide_form,
)
from services.page_inspector import PageTabSnapshot


def _field(
    key: str,
    label: str,
    *,
    field_type: str = "text",
    input_type: str = "text",
    required: bool = True,
    has_value: bool = False,
    **extra,
):
    return {
        "key": key,
        "tag": "select" if input_type == "select" else "input",
        "type": input_type,
        "autocomplete": "",
        "inputmode": "",
        "name": "",
        "label": label,
        "placeholder": "",
        "required": required,
        "max_length": 0,
        "has_value": has_value,
        "options": [],
        **extra,
    }


def _snapshot(*fields, **extra):
    return {
        "has_captcha": False,
        "fields": list(fields),
        "heading": "Verify your identity",
        "page_text": "",
        "submit_label": "Next",
        **extra,
    }


@pytest.mark.parametrize(
    ("field", "step_id"),
    [
        (_field("f1", "密码", input_type="password"), "password"),
        (_field("f1", "手機號碼", input_type="tel"), "phone"),
        (
            _field(
                "f1",
                "인증 코드",
                input_type="text",
                inputmode="numeric",
                max_length=6,
            ),
            "otp",
        ),
        (_field("f1", "Fecha de nacimiento", input_type="select"), "birthday"),
        (_field("f1", "郵便番号", input_type="text"), "address"),
        (_field("f1", "Adresse e-mail", input_type="email"), "email"),
        (_field("f1", "Code de vérification", input_type="text"), "otp"),
        (_field("f1", "Geburtsdatum", input_type="text"), "birthday"),
    ],
)
def test_analyze_form_snapshot_recognizes_multilingual_steps(field, step_id):
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(field),
        page_url="https://accounts.google.com/v3/signin/challenge",
        browser_state="waiting_manual",
        profile_id=1,
        target_id="tab-1",
    )

    assert form is not None
    assert form["step_id"] == step_id
    assert form["required"] is True
    assert form["step_key"]
    assert form["missing_fields"] == ["f1"]


def test_analyze_form_snapshot_never_returns_existing_or_sensitive_values():
    reset_guide_form_runtime_for_tests()
    snapshot = _snapshot(
        _field("filled", "密码", input_type="password", has_value=True),
        _field("f2", "2FA code", input_type="text", has_value=False),
        secret_value="TOP_SECRET_FIELD_VALUE",
        page_text="TOP_SECRET_PAGE_TEXT",
    )
    snapshot["fields"][0]["value"] = "TOP_SECRET_EXISTING_PASSWORD"

    form = analyze_form_snapshot(
        snapshot,
        page_url="https://accounts.google.com/signin?TL=TOP_SECRET_QUERY",
        browser_state="waiting_manual",
        profile_id=2,
        target_id="tab-2",
    )

    assert form is not None
    assert [field["key"] for field in form["fields"]] == ["f2"]
    rendered = repr(form)
    assert "TOP_SECRET" not in rendered


def test_analyze_form_snapshot_preserves_select_options_and_suppresses_captcha():
    reset_guide_form_runtime_for_tests()
    select = _field(
        "f1",
        "Birthday month",
        input_type="select",
        options=[
            {"value": "1", "label": "January"},
            {"value": "2", "label": "February"},
        ],
    )
    form = analyze_form_snapshot(
        _snapshot(select),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=3,
        target_id="tab-3",
    )
    assert form is not None
    assert form["fields"][0]["options"] == select["options"]

    captcha = analyze_form_snapshot(
        _snapshot(_field("f1", "验证码"), has_captcha=True),
        page_url="https://accounts.google.com/challenge/recaptcha",
        browser_state="waiting_manual",
        profile_id=3,
        target_id="tab-3",
    )
    assert captcha is None


def test_analyze_form_snapshot_uses_step_heading_for_generic_birthday_selects():
    reset_guide_form_runtime_for_tests()
    month = _field("f1", "Month", input_type="select")
    form = analyze_form_snapshot(
        _snapshot(month, heading="Your birthday"),
        page_url="https://accounts.google.com/signup",
        browser_state="waiting_manual",
        profile_id=31,
        target_id="tab-31",
    )
    assert form is not None
    assert form["step_id"] == "birthday"


def test_short_numeric_phone_field_is_not_misclassified_as_otp():
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(
            _field(
                "f1",
                "手机号",
                input_type="tel",
                inputmode="numeric",
                max_length=6,
            )
        ),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=32,
        target_id="tab-32",
    )
    assert form is not None
    assert form["step_id"] == "phone"


def test_form_requires_waiting_manual_or_stable_idle_page(monkeypatch):
    reset_guide_form_runtime_for_tests()
    now = [100.0]
    monkeypatch.setattr(guide_form.time, "monotonic", lambda: now[0])
    snapshot = _snapshot(_field("f1", "Phone", input_type="tel"))
    kwargs = {
        "page_url": "https://accounts.google.com/signin",
        "browser_state": "idle",
        "profile_id": 4,
        "target_id": "tab-4",
    }

    first = analyze_form_snapshot(snapshot, **kwargs)
    assert first is not None and first["required"] is False
    now[0] += 5.0
    second = analyze_form_snapshot(snapshot, **kwargs)
    assert second is not None and second["required"] is False
    now[0] += 2.0
    third = analyze_form_snapshot(snapshot, **kwargs)
    assert third is not None and third["required"] is True

    # 忙碌中的正常自动填写阶段不展示补填表单。
    busy_kwargs = {**kwargs, "profile_id": 5}
    busy = analyze_form_snapshot(
        snapshot,
        **{**busy_kwargs, "browser_state": "busy"},
    )
    assert busy is not None and busy["required"] is False


def test_idle_form_is_hidden_until_stable_threshold(monkeypatch):
    reset_guide_form_runtime_for_tests()
    now = [200.0]
    monkeypatch.setattr(guide_form.time, "monotonic", lambda: now[0])
    snapshot = _snapshot(_field("f1", "Phone", input_type="tel"))

    class _Target:
        target_id = "tab-idle"
        url = "https://accounts.google.com/signin"
        websocket_url = "ws://127.0.0.1:9222/devtools/page/tab-idle"

    monkeypatch.setattr(guide_form, "_select_target", lambda *a, **kw: _Target())
    monkeypatch.setattr(guide_form, "_evaluate_expression", lambda *a, **kw: snapshot)

    assert inspect_guide_form(9222, profile_id=33, browser_state="idle") is None
    now[0] += 6.0
    form = inspect_guide_form(9222, profile_id=33, browser_state="idle")
    assert form is not None
    assert form["required"] is True
    assert form["step_id"] == "phone"
    assert inspect_guide_form(9222, profile_id=33, browser_state="busy") is None


def test_inspection_expression_is_strictly_read_only():
    forbidden_dom_mutations = (
        "setAttribute",
        "removeAttribute",
        "appendChild",
        "insertBefore",
        "removeChild",
        "insertAdjacent",
        "document.write",
        "innerHTML",
        "outerHTML",
        "textContent =",
        "innerText =",
        ".value =",
        ".checked =",
        ".focus(",
        ".click(",
        ".dispatchEvent(",
    )
    assert "data-accops" not in _INSPECT_DOM_JS
    assert "data-accops" not in _SUBMIT_FORM_JS
    assert all(
        marker not in _INSPECT_DOM_JS for marker in forbidden_dom_mutations
    )


def test_stall_cache_resets_when_fields_disappear_or_busy(monkeypatch):
    reset_guide_form_runtime_for_tests()
    now = [300.0]
    monkeypatch.setattr(guide_form.time, "monotonic", lambda: now[0])
    snapshot = _snapshot(_field("f1", "Phone", input_type="tel"))
    common = {
        "page_url": "https://accounts.google.com/signin",
        "profile_id": 34,
        "target_id": "tab-cache",
    }

    first = analyze_form_snapshot(snapshot, browser_state="idle", **common)
    assert first is not None and first["required"] is False
    now[0] += 4.0
    assert analyze_form_snapshot(_snapshot(), browser_state="idle", **common) is None
    now[0] += 2.0
    after_gap = analyze_form_snapshot(snapshot, browser_state="idle", **common)
    assert after_gap is not None and after_gap["required"] is False
    now[0] += 5.0
    busy = analyze_form_snapshot(snapshot, browser_state="busy", **common)
    assert busy is not None and busy["required"] is False
    now[0] += 1.0
    after_busy = analyze_form_snapshot(snapshot, browser_state="idle", **common)
    assert after_busy is not None and after_busy["required"] is False


def test_stall_cache_resets_when_target_switches(monkeypatch):
    reset_guide_form_runtime_for_tests()
    now = [400.0]
    monkeypatch.setattr(guide_form.time, "monotonic", lambda: now[0])
    snapshot = _snapshot(_field("f1", "Phone", input_type="tel"))
    common = {
        "page_url": "https://accounts.google.com/signin",
        "profile_id": 35,
        "browser_state": "idle",
    }

    assert analyze_form_snapshot(snapshot, target_id="tab-a", **common)["required"] is False
    now[0] += 5.0
    assert analyze_form_snapshot(snapshot, target_id="tab-b", **common)["required"] is False
    now[0] += 1.0
    back_on_a = analyze_form_snapshot(snapshot, target_id="tab-a", **common)
    assert back_on_a is not None and back_on_a["required"] is False
    now[0] += 6.0
    stable_on_a = analyze_form_snapshot(snapshot, target_id="tab-a", **common)
    assert stable_on_a is not None and stable_on_a["required"] is True


def test_stall_cache_resets_when_document_reloads(monkeypatch):
    reset_guide_form_runtime_for_tests()
    now = [500.0]
    monkeypatch.setattr(guide_form.time, "monotonic", lambda: now[0])
    first_document = _snapshot(
        _field("f1", "Phone", input_type="tel"),
        document_id="document-1",
    )
    second_document = _snapshot(
        _field("f1", "Phone", input_type="tel"),
        document_id="document-2",
    )
    common = {
        "page_url": "https://accounts.google.com/signin",
        "profile_id": 40,
        "target_id": "tab-reloaded",
        "browser_state": "idle",
    }

    assert analyze_form_snapshot(first_document, **common)["required"] is False
    now[0] += 6.0
    assert analyze_form_snapshot(second_document, **common)["required"] is False
    now[0] += 6.0
    assert analyze_form_snapshot(second_document, **common)["required"] is True


def test_required_inference_prefers_native_metadata_then_falls_back():
    reset_guide_form_runtime_for_tests()
    explicit_group = analyze_form_snapshot(
        _snapshot(
            _field(
                "f1",
                "Phone",
                required_explicit=True,
                required_declared=True,
                optional_hint=False,
            ),
            _field(
                "f2",
                "Company",
                required=False,
                required_explicit=False,
                required_declared=False,
                optional_hint=False,
            ),
        ),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=36,
        target_id="tab-required-explicit",
    )
    assert explicit_group is not None
    assert [field["required"] for field in explicit_group["fields"]] == [True, False]

    fallback_group = analyze_form_snapshot(
        _snapshot(
            _field(
                "f1",
                "Address line",
                required=False,
                required_explicit=False,
                required_declared=False,
                optional_hint=False,
            ),
            _field(
                "f2",
                "Company (optional)",
                required=False,
                required_explicit=False,
                required_declared=False,
                optional_hint=True,
            ),
        ),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=36,
        target_id="tab-required-fallback",
    )
    assert fallback_group is not None
    assert [field["required"] for field in fallback_group["fields"]] == [True, False]

    aria_optional = analyze_form_snapshot(
        _snapshot(
            _field(
                "f1",
                "Phone",
                required=False,
                required_explicit=True,
                required_declared=True,
                optional_hint=True,
            )
        ),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=36,
        target_id="tab-required-conflict",
    )
    assert aria_optional is not None
    assert aria_optional["fields"][0]["required"] is True


@pytest.mark.parametrize(
    ("field", "sensitive_kind", "semantic_type"),
    [
        (
            _field("f1", "Card number", autocomplete="cc-number"),
            "card_number",
            "text",
        ),
        (
            _field("f1", "Security code", autocomplete="cc-csc"),
            "card_security_code",
            "text",
        ),
        (
            _field("f1", "Card security code", input_type="text"),
            "card_security_code",
            "text",
        ),
        (_field("f1", "Social Security Number"), "ssn", "text"),
        (_field("f1", "Passport number"), "passport", "text"),
        (_field("f1", "身份证号码"), "national_id", "text"),
        (_field("f1", "Taxpayer ID number"), "tax_id", "text"),
        (_field("f1", "Bank account number"), "bank_account", "text"),
        (_field("f1", "Password", input_type="password"), "password", "password"),
        (
            _field(
                "f1",
                "Verification code",
                inputmode="numeric",
                max_length=6,
            ),
            "otp",
            "otp",
        ),
    ],
)
def test_sensitive_fields_are_flagged_without_breaking_auth_types(
    field,
    sensitive_kind,
    semantic_type,
):
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(field),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=37,
        target_id=f"tab-sensitive-{sensitive_kind}",
    )
    assert form is not None
    recognized = form["fields"][0]
    assert recognized["sensitive"] is True
    assert recognized["sensitive_kind"] == sensitive_kind
    assert recognized["type"] == semantic_type


@pytest.mark.parametrize(
    "field",
    [
        _field(
            "f1",
            "Expiration date",
            input_type="select",
            autocomplete="cc-exp",
            options=[
                {"value": "12/29", "label": "12/29"},
                {"value": "01/30", "label": "01/30"},
            ],
        ),
        _field(
            "f1",
            "Expiration month",
            input_type="select",
            options=[
                {"value": "12", "label": "December"},
                {"value": "01", "label": "January"},
            ],
        ),
    ],
)
def test_card_expiry_keeps_type_and_step_label_without_password_masking(field):
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(field, heading="Credit card details"),
        page_url="https://payments.google.com/settings",
        browser_state="waiting_manual",
        profile_id=41,
        target_id="tab-card-expiry",
    )
    assert form is not None
    recognized = form["fields"][0]
    assert recognized["type"] == "card_expiry"
    assert recognized["sensitive"] is False
    assert recognized["sensitive_kind"] == ""
    assert recognized["options"] == field["options"]
    assert form["step_id"] == "card_expiry"
    assert form["step_label"] == "银行卡有效期"


def test_card_security_code_in_card_heading_does_not_become_otp():
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(_field("f1", "Security code"), heading="Credit card details"),
        page_url="https://payments.google.com/settings",
        browser_state="waiting_manual",
        profile_id=38,
        target_id="tab-card-heading",
    )
    assert form is not None
    assert form["fields"][0]["sensitive"] is True
    assert form["fields"][0]["sensitive_kind"] == "card_security_code"
    assert form["fields"][0]["type"] == "text"


def test_regular_phone_field_is_not_marked_sensitive():
    reset_guide_form_runtime_for_tests()
    form = analyze_form_snapshot(
        _snapshot(_field("f1", "Phone number", input_type="tel")),
        page_url="https://accounts.google.com/signin",
        browser_state="waiting_manual",
        profile_id=39,
        target_id="tab-phone",
    )
    assert form is not None
    assert form["fields"][0]["sensitive"] is False
    assert form["fields"][0]["sensitive_kind"] == ""


def test_step_key_is_stable_for_query_noise_and_changes_with_page_step():
    reset_guide_form_runtime_for_tests()
    snapshot = _snapshot(_field("f1", "Phone", input_type="tel"))
    common = {
        "browser_state": "waiting_manual",
        "profile_id": 6,
        "target_id": "tab-6",
    }
    a = analyze_form_snapshot(
        snapshot,
        page_url="https://accounts.google.com/signin?TL=secret-a",
        **common,
    )
    b = analyze_form_snapshot(
        snapshot,
        page_url="https://accounts.google.com/signin?TL=secret-b",
        **common,
    )
    c = analyze_form_snapshot(
        snapshot,
        page_url="https://accounts.google.com/signin/challenge/totp?TL=secret-c",
        **common,
    )

    assert a is not None and b is not None and c is not None
    assert a["step_key"] == b["step_key"]
    assert a["step_key"] != c["step_key"]
    assert "secret" not in a["step_key"]


def test_page_inspector_attaches_form_only_to_eligible_stages(monkeypatch):
    reset_guide_form_runtime_for_tests()
    tab = PageTabSnapshot(
        tab_id="TAB-1",
        url="https://accounts.google.com/v3/signin/challenge/pwd",
        title="Sign in",
        is_active=True,
    )
    form = {"required": True, "step_id": "password", "fields": []}
    captured: list[tuple[int | None, str, str]] = []
    monkeypatch.setattr(page_inspector, "fetch_cdp_tabs", lambda port: [tab])

    def fake_inspect(port, *, profile_id, target_id, last_action, browser_state):
        captured.append((profile_id, target_id, browser_state))
        return form

    monkeypatch.setattr(page_inspector, "inspect_guide_form", fake_inspect)

    waiting = page_inspector.inspect_browser_instance(
        profile_id=7,
        account_id=70,
        port=9222,
        last_action="password-change",
        browser_state="waiting_manual",
    )
    assert waiting.guide_form == form
    assert captured == [(7, "TAB-1", "waiting_manual")]

    captured.clear()
    with guide_form._stage_cache_lock:
        guide_form._stage_cache[(7, "tab-old")] = ("old-step", 1.0)
    busy = page_inspector.inspect_browser_instance(
        profile_id=7,
        account_id=70,
        port=9222,
        last_action="password-change",
        browser_state="busy",
    )
    assert busy.guide_form is None
    assert captured == []
    assert not any(key[0] == 7 for key in guide_form._stage_cache)

    recaptcha_tab = PageTabSnapshot(
        tab_id="TAB-2",
        url="https://accounts.google.com/v3/signin/challenge/recaptcha",
        title="Verify",
        is_active=True,
    )
    monkeypatch.setattr(page_inspector, "fetch_cdp_tabs", lambda port: [recaptcha_tab])
    captcha = page_inspector.inspect_browser_instance(
        profile_id=7,
        account_id=70,
        port=9222,
        last_action="password-change",
        browser_state="waiting_manual",
    )
    assert captcha.stage == "recaptcha"
    assert captcha.guide_form is None
    assert captured == []


class _FakeTarget:
    target_id = "TAB-9"
    url = "https://accounts.google.com/signin/challenge/totp"
    websocket_url = "ws://127.0.0.1:9222/devtools/page/TAB-9"


def _submission_snapshot(secret: str):
    return _snapshot(
        _field(
            "f1",
            "2FA code",
            inputmode="numeric",
            max_length=6,
            placeholder="6-digit code",
            match_signature="field-signature-1",
        )
        ,
        submit_signature="submit-signature-1",
        submit_index=0,
        submit_candidate_count=1,
        form_index=0,
        form_signature="form-signature-1",
    )


def test_submit_guide_form_validates_step_and_fills_without_echo(monkeypatch):
    reset_guide_form_runtime_for_tests()
    secret = "482913"
    snapshot = _submission_snapshot(secret)
    form = analyze_form_snapshot(
        snapshot,
        page_url=_FakeTarget.url,
        browser_state="waiting_manual",
        profile_id=9,
        target_id=_FakeTarget.target_id,
    )
    assert form is not None
    expressions: list[str] = []

    def fake_eval(_url, expression, **kwargs):
        expressions.append(expression)
        return snapshot if expression == _INSPECT_DOM_JS else {"ok": True, "submitted": True}

    monkeypatch.setattr(guide_form, "_select_target", lambda *a, **kw: _FakeTarget())
    monkeypatch.setattr(guide_form, "_evaluate_expression", fake_eval)

    result = submit_guide_form(
        9222,
        profile_id=9,
        target_id=_FakeTarget.target_id,
        browser_state="waiting_manual",
        step_key=form["step_key"],
        values={"f1": secret},
        submit=True,
    )

    assert result == {
        "ok": True,
        "filled": True,
        "submitted": True,
        "step_key": form["step_key"],
    }
    assert secret not in repr(result)
    assert len(expressions) == 2
    assert '"values":{"f1":"482913"}' in expressions[1]
    assert '"field_signatures":["field-signature-1"]' in expressions[1]
    assert '"submit_signature":"submit-signature-1"' in expressions[1]
    assert '"submit_candidate_count":1' in expressions[1]
    assert '"form_signature":"form-signature-1"' in expressions[1]


def test_submit_guide_form_rejects_stale_step_before_sending_secret(monkeypatch):
    reset_guide_form_runtime_for_tests()
    secret = "314159"
    snapshot = _submission_snapshot(secret)
    expressions: list[str] = []

    def fake_eval(_url, expression, **kwargs):
        expressions.append(expression)
        return snapshot

    monkeypatch.setattr(guide_form, "_select_target", lambda *a, **kw: _FakeTarget())
    monkeypatch.setattr(guide_form, "_evaluate_expression", fake_eval)

    with pytest.raises(GuideFormError) as exc_info:
        submit_guide_form(
            9222,
            profile_id=10,
            browser_state="waiting_manual",
            step_key="old-step-key",
            values={"f1": secret},
        )

    assert exc_info.value.code == "stale_step"
    assert exc_info.value.status_code == 409
    assert len(expressions) == 1
    assert secret not in str(exc_info.value)


def test_submit_guide_form_maps_page_validation_error_without_value(monkeypatch):
    reset_guide_form_runtime_for_tests()
    snapshot = _submission_snapshot("placeholder")
    form = analyze_form_snapshot(
        snapshot,
        page_url=_FakeTarget.url,
        browser_state="waiting_manual",
        profile_id=11,
        target_id=_FakeTarget.target_id,
    )
    assert form is not None
    calls = 0

    def fake_eval(_url, expression, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return snapshot
        return {"ok": False, "code": "invalid_value", "field": "f1"}

    monkeypatch.setattr(guide_form, "_select_target", lambda *a, **kw: _FakeTarget())
    monkeypatch.setattr(guide_form, "_evaluate_expression", fake_eval)

    with pytest.raises(GuideFormError) as exc_info:
        submit_guide_form(
            9222,
            profile_id=11,
            browser_state="waiting_manual",
            step_key=form["step_key"],
            values={"f1": "SECRET_BAD_OPTION"},
        )
    assert exc_info.value.code == "invalid_value"
    assert "SECRET_BAD_OPTION" not in str(exc_info.value)


def test_submit_guide_form_maps_dom_recalculation_mismatch_to_stale(monkeypatch):
    reset_guide_form_runtime_for_tests()
    snapshot = _submission_snapshot("placeholder")
    form = analyze_form_snapshot(
        snapshot,
        page_url=_FakeTarget.url,
        browser_state="waiting_manual",
        profile_id=13,
        target_id=_FakeTarget.target_id,
    )
    assert form is not None
    calls = 0

    def fake_eval(_url, expression, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return snapshot
        return {"ok": False, "code": "stale_step"}

    monkeypatch.setattr(guide_form, "_select_target", lambda *a, **kw: _FakeTarget())
    monkeypatch.setattr(guide_form, "_evaluate_expression", fake_eval)

    with pytest.raises(GuideFormError) as exc_info:
        submit_guide_form(
            9222,
            profile_id=13,
            browser_state="waiting_manual",
            step_key=form["step_key"],
            values={"f1": "482913"},
        )
    assert exc_info.value.code == "stale_step"
    assert exc_info.value.status_code == 409


def test_submit_expression_recomputes_fields_and_button_without_dom_markers():
    assert "resolveFormContext()" in _SUBMIT_FORM_JS
    assert "field_signatures" in _SUBMIT_FORM_JS
    assert "submit_signature" in _SUBMIT_FORM_JS
    assert "context.formSignature !== payload.form_signature" in _SUBMIT_FORM_JS
    assert "const initialSurface = context.surface;" in _SUBMIT_FORM_JS
    assert "const initialForm = context.surfaceForm;" in _SUBMIT_FORM_JS
    assert "const initialButton = context.buttons.selected;" in _SUBMIT_FORM_JS
    assert "if (element && !element.isConnected) return false;" in _SUBMIT_FORM_JS
    assert "resolveButtonSelection(initialSurface).selected" in _SUBMIT_FORM_JS
    assert 'const forms = deepElements("form")' not in _SUBMIT_FORM_JS
    assert "stale_step" in _SUBMIT_FORM_JS
    assert "data-accops" not in _SUBMIT_FORM_JS


def _find_chrome_binary() -> str | None:
    candidates = [
        os.environ.get("GOOGLE_CHROME_BIN", ""),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/Applications/Chromium.app/Contents/MacOS/Chromium",
        shutil.which("google-chrome") or "",
        shutil.which("google-chrome-stable") or "",
        shutil.which("chromium") or "",
        shutil.which("chromium-browser") or "",
    ]
    return next((path for path in candidates if path and os.access(path, os.X_OK)), None)


def _free_local_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@contextmanager
def _real_chrome_page():
    chrome = _find_chrome_binary()
    if not chrome:
        pytest.skip("本机未安装可用于 DOM 回归测试的 Chrome/Chromium")
    port = _free_local_port()
    profile_dir = tempfile.mkdtemp(prefix="accops-guide-form-chrome-")
    process = subprocess.Popen(
        [
            chrome,
            "--headless=new",
            "--disable-gpu",
            "--disable-extensions",
            "--disable-background-networking",
            "--no-first-run",
            "--no-default-browser-check",
            "--remote-debugging-address=127.0.0.1",
            f"--remote-debugging-port={port}",
            f"--user-data-dir={profile_dir}",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + 12.0
        target: dict[str, object] | None = None
        while time.monotonic() < deadline:
            if process.poll() is not None:
                raise RuntimeError("Chrome 在 DOM 回归测试启动阶段退出")
            try:
                with urllib.request.urlopen(
                    f"http://127.0.0.1:{port}/json/list",
                    timeout=0.5,
                ) as response:
                    entries = json.loads(response.read().decode("utf-8"))
                pages = [
                    entry
                    for entry in entries
                    if isinstance(entry, dict)
                    and entry.get("type") == "page"
                    and str(entry.get("url") or "").startswith("about:blank")
                ]
                if pages:
                    target = pages[0]
                    break
            except Exception:
                pass
            time.sleep(0.1)
        if target is None:
            raise RuntimeError("等待 Chrome DOM 回归测试页面超时")
        yield port, str(target["id"]), str(target["webSocketDebuggerUrl"])
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        shutil.rmtree(profile_dir, ignore_errors=True)


def _navigate_chrome_case(websocket_url: str, html: str, case_name: str) -> None:
    url = "data:text/html;charset=utf-8," + quote(html, safe="")
    with connect(
        websocket_url,
        max_size=8 * 1024 * 1024,
        open_timeout=5,
        close_timeout=1,
    ) as websocket:
        websocket.send(
            json.dumps(
                {
                    "id": 1,
                    "method": "Page.navigate",
                    "params": {"url": url},
                }
            )
        )
        while True:
            message = json.loads(websocket.recv(timeout=5))
            if message.get("id") == 1:
                if message.get("error"):
                    raise RuntimeError("Chrome 页面导航失败")
                result = message.get("result") or {}
                if result.get("errorText"):
                    raise RuntimeError(f"Chrome 页面导航失败: {result['errorText']}")
                break

    deadline = time.monotonic() + 8.0
    case_literal = json.dumps(case_name)
    while time.monotonic() < deadline:
        try:
            ready = _evaluate_expression(
                websocket_url,
                f"(() => window.__guideCase === {case_literal}"
                " && document.readyState === 'complete')()",
            )
            if ready is True:
                return
        except Exception:
            pass
        time.sleep(0.05)
    raise AssertionError(f"Chrome DOM 回归页面未就绪: {case_name}")


@pytest.mark.parametrize(
    ("case_name", "html"),
    [
        (
            "form-detached",
            """<!doctype html><html><body>
              <div id="surface" role="dialog">
                <form id="old-form">
                  <input id="code" aria-label="Verification code" required>
                </form>
                <button id="old-button" type="button">Continue</button>
              </div>
              <div id="new-surface" role="dialog" style="display:none">
                <button id="unrelated" type="button">Continue</button>
              </div>
              <script>
                window.__clicks = [];
                document.querySelector('#old-button').addEventListener(
                  'click', () => window.__clicks.push('old-button')
                );
                document.querySelector('#unrelated').addEventListener(
                  'click', () => window.__clicks.push('unrelated')
                );
                document.querySelector('#code').addEventListener('input', () => {
                  document.querySelector('#old-form').remove();
                  document.querySelector('#new-surface').style.display = 'block';
                });
                window.__guideCase = 'form-detached';
              </script>
            </body></html>""",
        ),
        (
            "button-replaced",
            """<!doctype html><html><body>
              <div id="surface" role="dialog">
                <form id="old-form">
                  <input id="code" aria-label="Verification code" required>
                  <button id="old-button" type="button">Continue</button>
                </form>
              </div>
              <button id="unrelated" type="button">Continue</button>
              <script>
                window.__clicks = [];
                document.querySelector('#old-button').addEventListener(
                  'click', () => window.__clicks.push('old-button')
                );
                document.querySelector('#unrelated').addEventListener(
                  'click', () => window.__clicks.push('unrelated')
                );
                document.querySelector('#code').addEventListener('input', () => {
                  const replacement = document.createElement('button');
                  replacement.type = 'button';
                  replacement.textContent = 'Continue';
                  replacement.addEventListener(
                    'click', () => window.__clicks.push('replacement')
                  );
                  document.querySelector('#old-button').replaceWith(replacement);
                });
                window.__guideCase = 'button-replaced';
              </script>
            </body></html>""",
        ),
        (
            "surface-replaced",
            """<!doctype html><html><body>
              <div id="surface" role="dialog">
                <form>
                  <input id="code" aria-label="Verification code" required>
                  <button id="old-button" type="button">Continue</button>
                </form>
              </div>
              <div id="new-surface" role="dialog" style="display:none">
                <button id="unrelated" type="button">Continue</button>
              </div>
              <script>
                window.__clicks = [];
                document.querySelector('#old-button').addEventListener(
                  'click', () => window.__clicks.push('old-button')
                );
                document.querySelector('#unrelated').addEventListener(
                  'click', () => window.__clicks.push('unrelated')
                );
                document.querySelector('#code').addEventListener('input', () => {
                  document.querySelector('#surface').remove();
                  document.querySelector('#new-surface').style.display = 'block';
                });
                window.__guideCase = 'surface-replaced';
              </script>
            </body></html>""",
        ),
    ],
)
def test_real_chrome_rejects_replaced_form_button_or_surface(case_name, html):
    reset_guide_form_runtime_for_tests()
    with _real_chrome_page() as (port, target_id, websocket_url):
        _navigate_chrome_case(websocket_url, html, case_name)
        form = inspect_guide_form(
            port,
            profile_id=51,
            target_id=target_id,
            browser_state="waiting_manual",
        )
        assert form is not None and form["required"] is True

        with pytest.raises(GuideFormError) as exc_info:
            submit_guide_form(
                port,
                profile_id=51,
                target_id=target_id,
                browser_state="waiting_manual",
                step_key=form["step_key"],
                values={"f1": "123456"},
                submit=True,
            )

        assert exc_info.value.code == "stale_step"
        time.sleep(0.08)
        assert _evaluate_expression(websocket_url, "window.__clicks") == []


def test_real_chrome_delayed_button_is_scoped_to_live_initial_surface():
    reset_guide_form_runtime_for_tests()
    delayed_surface_html = """<!doctype html><html><body>
      <div id="surface" role="dialog">
        <form><input id="code" aria-label="Verification code" required></form>
      </div>
      <button id="outside" type="button">Continue</button>
      <script>
        window.__clicks = [];
        document.querySelector('#outside').addEventListener(
          'click', () => window.__clicks.push('outside')
        );
        document.querySelector('#code').addEventListener('change', () => {
          setTimeout(() => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = 'Continue';
            button.addEventListener('click', () => window.__clicks.push('late'));
            document.querySelector('#surface').appendChild(button);
          }, 30);
        });
        window.__guideCase = 'delayed-surface';
      </script>
    </body></html>"""
    no_surface_html = """<!doctype html><html><body>
      <input id="code" aria-label="Verification code" required>
      <script>
        window.__clicks = [];
        document.querySelector('#code').addEventListener('input', () => {
          setTimeout(() => {
            const button = document.createElement('button');
            button.type = 'button';
            button.textContent = 'Continue';
            button.addEventListener('click', () => window.__clicks.push('global-late'));
            document.body.appendChild(button);
          }, 20);
        });
        window.__guideCase = 'no-surface';
      </script>
    </body></html>"""

    with _real_chrome_page() as (port, target_id, websocket_url):
        _navigate_chrome_case(websocket_url, delayed_surface_html, "delayed-surface")
        form = inspect_guide_form(
            port,
            profile_id=52,
            target_id=target_id,
            browser_state="waiting_manual",
        )
        assert form is not None and form["has_submit_button"] is False
        result = submit_guide_form(
            port,
            profile_id=52,
            target_id=target_id,
            browser_state="waiting_manual",
            step_key=form["step_key"],
            values={"f1": "123456"},
            submit=True,
        )
        assert result["submitted"] is True
        time.sleep(0.1)
        assert _evaluate_expression(websocket_url, "window.__clicks") == ["late"]

        _navigate_chrome_case(websocket_url, no_surface_html, "no-surface")
        no_surface_form = inspect_guide_form(
            port,
            profile_id=53,
            target_id=target_id,
            browser_state="waiting_manual",
        )
        assert no_surface_form is not None
        assert no_surface_form["has_submit_button"] is False
        with pytest.raises(GuideFormError) as exc_info:
            submit_guide_form(
                port,
                profile_id=53,
                target_id=target_id,
                browser_state="waiting_manual",
                step_key=no_surface_form["step_key"],
                values={"f1": "123456"},
                submit=True,
            )
        assert exc_info.value.code == "submit_unavailable"
        time.sleep(0.1)
        assert _evaluate_expression(websocket_url, "window.__clicks") == []


def test_form_routes_and_validation_errors_do_not_echo_input(monkeypatch):
    reset_guide_form_runtime_for_tests()
    secret = "ROUTE_SECRET_482913"

    class _Manager:
        def inspect_guide_form(self, profile_id):
            return {"profile_id": profile_id, "guide_form": {"step_key": "abc"}}

        def submit_guide_form(self, profile_id, **kwargs):
            assert kwargs["values"] == {"f1": "482913"}
            return {"ok": True, "filled": True, "submitted": True}

    monkeypatch.setattr(browser_router, "browser_manager", _Manager())
    app.dependency_overrides[verify_token] = lambda: True
    try:
        client = TestClient(app)
        form_state = client.get("/api/v1/browser-profiles/12/form-state")
        assert form_state.status_code == 200
        assert form_state.json()["profile_id"] == 12

        submitted = client.post(
            "/api/v1/browser-profiles/12/form-submit",
            json={"step_key": "abc", "values": {"f1": "482913"}, "submit": True},
        )
        assert submitted.status_code == 200
        assert submitted.json()["submitted"] is True
        assert "482913" not in submitted.text

        invalid = client.post(
            "/api/v1/browser-profiles/12/form-submit",
            json={"step_key": "abc", "values": {"f1": secret * 400}},
        )
        assert invalid.status_code == 422
        assert secret not in invalid.text
    finally:
        app.dependency_overrides.clear()
