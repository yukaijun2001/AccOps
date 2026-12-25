"""登出除当前会话外的 Google 设备：状态机与 WebSocket 接线测试。"""

from __future__ import annotations

import json
import re
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import automation, automation_ws
from services.automation.core import device_signout_ops, totp_rebind_ops
from services.automation.core.device_signout_ops import (
    _SIGNED_OUT_MARKERS,
    SIGNOUT_OTHER_DEVICES_ACTION,
    _contains_any,
    signout_other_devices_sync,
)
from services.automation.job_manager import automation_job_manager
from services.automation.types import AutomationResult, ErrorCode
from services.page_inspector import PageTabSnapshot, classify_tab_state


@pytest.fixture(autouse=True)
def _clean_state(monkeypatch):
    automation_job_manager.clear()
    monkeypatch.setattr(device_signout_ops, "_sleep_cancellable", lambda seconds, cancel_token=None: None)
    monkeypatch.setattr(device_signout_ops, "wait_page_stable", lambda page, **kwargs: True)
    monkeypatch.setattr(totp_rebind_ops, "wait_page_stable", lambda page, **kwargs: True)
    monkeypatch.setattr(
        totp_rebind_ops,
        "_page_text_snapshot",
        lambda page: (page.url, page.html, page.text),
    )
    monkeypatch.setattr(device_signout_ops, "LIST_READY_TIMEOUT", 0.1)
    monkeypatch.setattr(device_signout_ops, "DETAIL_READY_TIMEOUT", 0.1)
    monkeypatch.setattr(device_signout_ops, "SIGN_OUT_SETTLE_TIMEOUT", 0.1)
    monkeypatch.setattr(device_signout_ops, "MAX_TOTAL_SECONDS", 5.0)
    yield
    automation_job_manager.clear()


class _FakeElement:
    def __init__(self, on_click):
        self._on_click = on_click

    def click(self, **_kwargs):
        self._on_click()
        return True


class _FakeSignoutPage:
    """模拟 security → Your devices → 设备详情 → Sign out 确认弹窗。"""

    def __init__(
        self,
        *,
        hide_current_marker: bool = False,
        ignore_signout: bool = False,
        extra_rows: list[dict] | None = None,
        detail_requires_reauth: bool = False,
    ):
        self.hide_current_marker = hide_current_marker
        self.ignore_signout = ignore_signout
        self.detail_requires_reauth = detail_requires_reauth
        self.detail_reauth_done = False
        self.devices = [
            {"id": "current-mac", "name": "This Mac", "current": True, "active": True},
            {"id": "other-mac", "name": "MacBook Pro", "current": False, "active": True},
            {"id": "other-win", "name": "Chrome on Windows", "current": False, "active": True},
        ]
        self.devices.extend(extra_rows or [])
        self.state = "security"
        self.current_device_id = ""
        self.has_dialog = False
        self.dialog_text = ""
        self.button_marker = ""
        self.clicks: list[str] = []
        self._apply_state("security")

    def _device(self, device_id: str) -> dict | None:
        return next((item for item in self.devices if item["id"] == device_id), None)

    def _selected_device(self) -> dict:
        return self._device(self.current_device_id) or self.devices[0]

    def _apply_state(self, state: str):
        self.state = state
        self.has_dialog = False
        self.dialog_text = ""
        self.button_marker = ""
        if state == "security":
            self.url = "https://myaccount.google.com/security?hl=en"
            self.html = "<div>Security & sign-in</div>"
            self.text = "Security & sign-in\nYour devices\nManage all devices"
        elif state == "list":
            self.url = "https://myaccount.google.com/device-activity?hl=en"
            self.html = "<div>Your devices</div>"
            lines = ["Your devices", "Devices you're signed in on"]
            for index, device in enumerate(self.devices, start=1):
                if not device.get("active"):
                    status = "Signed out"
                elif device["current"] and not self.hide_current_marker:
                    status = "Your current session"
                else:
                    status = "Last used today"
                lines.append(f"{device['name']}\n{status}\nDevice {index}")
            self.text = "\n".join(lines)
        elif state == "detail":
            device = self._selected_device()
            self.url = f"https://myaccount.google.com/device-activity/{device['id']}?hl=en"
            self.html = f"<div>{device['name']}</div>"
            status = (
                "Signed out"
                if not device.get("active")
                else "Your current session"
                if device["current"]
                else "Recent activity"
            )
            self.text = f"{device['name']}\n{status}\nBack to Your devices"
        elif state == "dialog":
            device = self._selected_device()
            self.url = f"https://myaccount.google.com/device-activity/{device['id']}?hl=en"
            self.html = f'<div role="dialog">Sign out on {device["name"]}?</div>'
            self.has_dialog = True
            self.dialog_text = f"Sign out on {device['name']}?\nCancel\nSign out"
            self.text = f"{device['name']}\nRecent activity\nBack to Your devices"
        elif state == "auth":
            self.url = "https://accounts.google.com/v3/signin/challenge/totp?hl=en"
            self.html = "<div>Verify it's you</div>"
            self.text = "Verify it's you\nGet a verification code from the Google Authenticator app\nEnter code"
        else:  # pragma: no cover
            raise AssertionError(state)

    def _marker_for_row(self, script: str) -> dict:
        match = re.search(r'const targetId = ("(?:\\.|[^"])*")', script)
        target_id = json.loads(match.group(1)) if match else ""
        device = self._device(target_id)
        if device:
            self.current_device_id = device["id"]
        return device or {}

    def _press_button(self, marker: str):
        self.clicks.append(marker)
        self.button_marker = ""
        if marker == "manage-devices" and self.state == "security":
            self._apply_state("list")
            return
        if marker == "detail-signout" and self.state == "detail":
            self._apply_state("dialog")
            return
        if marker == "confirm-signout" and self.state == "dialog":
            device = self._selected_device()
            if not self.ignore_signout:
                device["active"] = False
            device["signed_out_once"] = True
            self._apply_state("list")

    def get(self, url: str):
        if "myaccount.google.com/security" in url:
            self._apply_state("security")
        elif "myaccount.google.com/device-activity" in url:
            self._apply_state("list")
        return True

    def ele(self, selector: str, timeout: float = 0):
        if selector == 'css:[data-accops-signout-row="1"]' and self.current_device_id:
            return _FakeElement(self._open_selected_device)
        if selector == 'css:[data-accops-rebind-btn="1"]' and self.button_marker:
            marker = self.button_marker
            return _FakeElement(lambda m=marker: self._press_button(m))
        return None

    def _open_selected_device(self):
        if self.detail_requires_reauth and not self.detail_reauth_done:
            self._apply_state("auth")
            return
        self._apply_state("detail")

    def run_js(self, script: str):
        if "accops-signout-list" in script:
            rows = []
            for index, device in enumerate(self.devices):
                current = bool(device["current"]) and not self.hide_current_marker
                href = (
                    device.get("href")
                    or f"https://myaccount.google.com/device-activity/{device['id']}?hl=en"
                )
                status = (
                    "Signed out"
                    if not device.get("active")
                    else device.get("status")
                    if device.get("status")
                    else "Your current session"
                    if current
                    else "Recent activity"
                )
                rows.append(
                    {
                        "id": device["id"],
                        "href": href,
                        "index": index,
                        "text": f"{device['name']} {status}",
                        "current": current,
                        "signed_out": not device.get("active"),
                    }
                )
            return {"ready": bool(rows), "rows": rows}

        if "accops-signout-row-target" in script:
            device = self._marker_for_row(script)
            return bool(device)

        if "accops-signout-has-button" in script:
            if self.has_dialog:
                return True
            if self.state != "detail":
                return False
            device = self._selected_device()
            return bool(device.get("active")) and not bool(device["current"])

        if "has_dialog: false" in script:
            return {"has_dialog": self.has_dialog, "text": self.dialog_text}

        if "data-accops-rebind-btn" in script:
            if self.state == "security" and '"manage all devices"' in script:
                self.button_marker = "manage-devices"
            elif self.has_dialog:
                self.button_marker = "confirm-signout"
            elif self.state == "detail" and self._selected_device().get("active"):
                self.button_marker = "detail-signout"
            else:
                self.button_marker = ""
            return bool(self.button_marker)
        return ""


def _run(page: _FakeSignoutPage, monkeypatch, steps: list[dict] | None = None) -> AutomationResult:
    monkeypatch.setattr(
        device_signout_ops,
        "safe_navigate",
        lambda p, url, **kwargs: p.get(url),
    )
    return signout_other_devices_sync(
        page,
        email="owner@gmail.com",
        current_password="example-password",
        totp_secret="",
        on_step=steps.append if steps is not None else None,
    )


def test_signout_other_devices_keeps_current_session_and_signs_out_all_others(monkeypatch):
    page = _FakeSignoutPage()
    steps: list[dict] = []

    result = _run(page, monkeypatch, steps)

    assert result.success is True
    assert result.extra == {"signed_out_count": 2, "current_session_kept": True}
    assert "已登出 2 台其他设备" in result.message
    assert page.devices[0]["active"] is True
    assert page.devices[1]["active"] is False
    assert page.devices[2]["active"] is False
    assert page.clicks.count("detail-signout") == 2
    assert page.clicks.count("confirm-signout") == 2
    assert any(step["name"] == "保留当前设备会话" and step["status"] == "skip" for step in steps)
    assert any(step["name"] == "登出其他设备" and step["status"] == "ok" for step in steps)


def test_signout_logs_out_all_grouped_sessions_including_inactive(monkeypatch):
    """同一电脑分组中的全部子会话都必须处理，包括长期 Inactive 的历史会话。"""
    grouped_sessions = [
        {
            "id": "windows-tiktok-aug17",
            "name": "Windows Aug 17 TikTok",
            "status": "Inactive for 129 days",
            "current": False,
            "active": True,
        },
        {
            "id": "windows-tiktok-aug15",
            "name": "Windows Aug 15 TikTok",
            "status": "Inactive for 131 days",
            "current": False,
            "active": True,
        },
        {
            "id": "windows-openai-nov12",
            "name": "Windows Last activity Nov 12 OpenAI",
            "status": "Last activity: Nov 12",
            "current": False,
            "active": True,
        },
    ]
    page = _FakeSignoutPage(extra_rows=grouped_sessions)

    result = _run(page, monkeypatch)

    assert result.success is True
    assert result.extra == {"signed_out_count": 5, "current_session_kept": True}
    assert page.devices[0]["active"] is True
    assert page.devices[0].get("signed_out_once") is None
    for session_id in (
        "windows-tiktok-aug17",
        "windows-tiktok-aug15",
        "windows-openai-nov12",
    ):
        session = page._device(session_id)
        assert session is not None
        assert session["active"] is False
        assert session["signed_out_once"] is True
    assert page.clicks.count("detail-signout") == 5
    assert page.clicks.count("confirm-signout") == 5


def test_device_list_js_prefers_grouped_session_links_over_wrapper_cards():
    """分组容器与内部会话链接同时存在时，只把最内层会话候选交给状态机。"""
    script = device_signout_ops._JS_LIST_DEVICES

    assert '[data-device-id], a[href*="device-activity/"]' in script
    assert "rawDeviceRows.some((other) => other !== el && el.contains && el.contains(other))" in script
    assert "href: detailHrefFor(el)" in script
    assert _contains_any("Windows Aug 17 TikTok Inactive for 129 days", _SIGNED_OUT_MARKERS) is False


def test_signout_skips_current_device_even_when_list_marker_is_missing(monkeypatch):
    """列表没有当前会话标记时，仍须在详情页二次识别，绝不对当前设备点 Sign out。"""
    page = _FakeSignoutPage(hide_current_marker=True)

    result = _run(page, monkeypatch)

    assert result.success is True
    assert result.extra["signed_out_count"] == 2
    assert page.devices[0]["active"] is True
    assert page.devices[0].get("signed_out_once") is None
    assert page.clicks.count("detail-signout") == 2
    assert page.clicks.count("confirm-signout") == 2


def test_signout_completes_detail_reauth_without_losing_target_device(monkeypatch):
    page = _FakeSignoutPage(detail_requires_reauth=True)

    def fake_complete_device_reauth(*args, **kwargs):
        page.detail_reauth_done = True
        page._apply_state("detail")
        return None

    monkeypatch.setattr(
        device_signout_ops,
        "_complete_device_reauth",
        fake_complete_device_reauth,
    )

    result = _run(page, monkeypatch)

    assert result.success is True
    assert result.extra["signed_out_count"] == 2
    assert page.devices[0]["active"] is True
    assert page.devices[1]["active"] is False
    assert page.devices[2]["active"] is False


def test_ready_path_prefix_accepts_device_page_without_navigating_away(monkeypatch):
    page = _FakeSignoutPage()
    page.current_device_id = "other-mac"
    page._apply_state("detail")
    nav_calls: list[str] = []
    monkeypatch.setattr(
        device_signout_ops,
        "safe_navigate",
        lambda p, url, **kwargs: nav_calls.append(url) or True,
    )

    result = device_signout_ops._complete_device_reauth(
        page,
        email="owner@gmail.com",
        current_password="example-password",
        totp_secret="",
        recovery_email="",
        tracker=device_signout_ops.StepTracker("signout-others"),
    )

    assert result is None
    assert nav_calls == []


def test_signout_returns_success_when_only_current_or_already_signed_out_devices_exist(monkeypatch):
    page = _FakeSignoutPage(
        extra_rows=[
            {"id": "old-phone", "name": "Old phone", "current": False, "active": False},
            {"id": "old-tablet", "name": "Old tablet", "current": False, "active": False},
        ]
    )
    page.devices[1]["active"] = False
    page.devices[2]["active"] = False

    result = _run(page, monkeypatch)

    assert result.success is True
    assert result.extra["signed_out_count"] == 0
    assert "没有需要登出" in result.message
    assert "detail-signout" not in page.clicks
    assert "confirm-signout" not in page.clicks


def test_signout_stops_after_same_active_device_survives_two_attempts(monkeypatch):
    page = _FakeSignoutPage(ignore_signout=True)

    result = _run(page, monkeypatch)

    assert result.success is False
    assert "仍显示为活跃会话" in result.message
    assert page.clicks.count("confirm-signout") == 2
    assert page.devices[0]["active"] is True


def test_signout_preserves_retry_action_when_google_requires_manual_verification(monkeypatch):
    page = _FakeSignoutPage()
    captured: dict = {}

    def fake_ensure_ready(*args, **kwargs):
        captured.update(kwargs)
        return kwargs["tracker"].result(
            False,
            "Google 要求人机验证，请在远程桌面完成后继续",
            step="recaptcha",
            extra={
                "needs_manual": True,
                "resume_action": kwargs["resume_action"],
                "current_url": "https://accounts.google.com/v3/signin/challenge/recaptcha",
            },
            error_code=ErrorCode.CAPTCHA_REQUIRED,
        )

    monkeypatch.setattr(device_signout_ops, "_ensure_ready_for_rebind", fake_ensure_ready)
    page.url = "https://accounts.google.com/v3/signin/challenge/recaptcha"
    page.html = "<div>reCAPTCHA</div>"
    page.text = "Verify it's you\nreCAPTCHA"

    result = signout_other_devices_sync(
        page,
        email="owner@gmail.com",
        current_password="example-password",
    )

    assert result.success is False
    assert result.error_code == ErrorCode.CAPTCHA_REQUIRED
    assert result.extra["needs_manual"] is True
    assert result.extra["resume_action"] == SIGNOUT_OTHER_DEVICES_ACTION
    assert captured["resume_action"] == "signout-others"
    assert captured["task_label"] == "登出其他设备"
    assert page.clicks == []


def test_signed_out_marker_detection_is_case_insensitive():
    assert _contains_any("This device was Signed Out", _SIGNED_OUT_MARKERS) is True
    assert _contains_any("Sign out on Mac OS?", _SIGNED_OUT_MARKERS) is False


def test_page_inspector_recognizes_device_signout_flow_and_resume_action():
    list_tab = PageTabSnapshot(
        tab_id="1",
        url="https://myaccount.google.com/device-activity?hl=en",
        title="Your devices",
        is_active=True,
    )
    list_state = classify_tab_state(list_tab, last_action="signout-others")
    assert list_state.flow == "device_signout"
    assert list_state.stage == "device_list"
    assert list_state.can_auto_resume is True

    detail_tab = PageTabSnapshot(
        tab_id="2",
        url="https://myaccount.google.com/device-activity/device-123?hl=en",
        title="Device",
    )
    detail_state = classify_tab_state(detail_tab, last_action="signout-others")
    assert detail_state.flow == "device_signout"
    assert detail_state.stage == "device_detail"

    security_tab = PageTabSnapshot(
        tab_id="3",
        url="https://myaccount.google.com/security?hl=en",
        title="Security",
    )
    security_state = classify_tab_state(security_tab, last_action="signout-others")
    assert security_state.flow == "device_signout"
    assert security_state.stage == "security_hub"

    recaptcha_tab = PageTabSnapshot(
        tab_id="4",
        url="https://accounts.google.com/v3/signin/challenge/recaptcha?hl=en",
        title="Verify it's you",
    )
    recaptcha_state = classify_tab_state(recaptcha_tab, last_action="signout-others")
    assert recaptcha_state.flow == "device_signout"
    assert recaptcha_state.stage == "recaptcha"
    assert recaptcha_state.needs_manual is True


def _fake_ctx() -> dict:
    return {
        "account_id": 42,
        "profile_id": 9,
        "email": "owner@gmail.com",
        "password": "example-password",
        "totp_secret": "",
        "recovery_email": "",
        "payment_config": None,
        "verification_url": "",
        "saved_cookies": "",
        "data": {},
    }


@pytest.fixture
def ws_test_app():
    app = FastAPI()
    app.include_router(automation.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")
    return app


def test_ws_signout_other_devices_runs_runner_and_saves_cookies(ws_test_app, monkeypatch):
    called: dict = {}
    cookie_calls: list[tuple] = []
    account_updates: list[dict] = []

    async def fake_run_signout_other_devices(
        profile_id,
        email,
        current_password,
        totp_secret="",
        recovery_email="",
        on_step=None,
        cancel_token=None,
    ):
        called.update(
            {
                "profile_id": profile_id,
                "email": email,
                "current_password": current_password,
                "totp_secret": totp_secret,
            }
        )
        on_step({"type": "step", "name": "登出其他设备", "status": "ok", "message": "1 台"})
        return AutomationResult(
            True,
            "已登出 1 台其他设备，当前会话保持登录",
            step="signout_others",
            extra={"signed_out_count": 1, "current_session_kept": True},
        )

    monkeypatch.setattr(automation_ws, "_prepare_job_context", lambda account_id, action, data: (_fake_ctx(), None))
    monkeypatch.setattr(automation_ws, "run_signout_other_devices", fake_run_signout_other_devices)
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda account_id, profile_id: cookie_calls.append((account_id, profile_id)),
    )
    monkeypatch.setattr(
        automation_ws,
        "update_account_fields",
        lambda account_id, **fields: account_updates.append({"account_id": account_id, **fields}),
    )

    token = create_access_token({"sub": "admin"})
    messages: list[dict] = []
    with TestClient(ws_test_app) as client, client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws:
        ws.send_json(
            {
                "action": "signout-others",
                "account_id": 42,
                "op_key": "signout-others",
            }
        )
        while True:
            msg = ws.receive_json()
            messages.append(msg)
            if msg.get("type") in ("result", "error"):
                break

    assert called == {
        "profile_id": 9,
        "email": "owner@gmail.com",
        "current_password": "example-password",
        "totp_secret": "",
    }
    assert cookie_calls == [(42, 9)]
    assert account_updates == []
    result_msg = messages[-1]
    assert result_msg["type"] == "result"
    assert result_msg["success"] is True
    assert "当前会话保持登录" in result_msg["message"]


def test_prepare_job_context_accepts_signout_without_totp(monkeypatch):
    class _FakeQuery:
        def __init__(self, result):
            self._result = result

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self._result if not isinstance(self._result, list) else None

        def all(self):
            return self._result if isinstance(self._result, list) else [self._result]

    class _FakeDb:
        def query(self, model):
            if model.__name__ == "Account":
                return _FakeQuery(self.account)
            if model.__name__ == "BrowserProfile":
                return _FakeQuery([self.profile])
            raise AssertionError(model)

    from contextlib import contextmanager

    db = _FakeDb()
    db.account = SimpleNamespace(
        id=7,
        email="owner@gmail.com",
        password="example-password",
        totp_secret="",
        recovery_email="",
        notes="",
        cookies_json="",
    )
    db.profile = SimpleNamespace(id=11, account_id=7)

    @contextmanager
    def fake_db_session():
        yield db

    monkeypatch.setattr(automation_ws, "get_db_session", fake_db_session)
    monkeypatch.setattr(automation_ws.browser_manager, "is_running", lambda profile_id: True)

    ctx, err = automation_ws._prepare_job_context(7, "signout-others", {})

    assert err is None
    assert ctx is not None
    assert ctx["profile_id"] == 11
    assert ctx["totp_secret"] == ""
