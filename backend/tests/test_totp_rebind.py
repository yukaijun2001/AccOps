"""Google 账号换绑 2FA（Authenticator）流程、结果校验与前端可见结果脱敏测试。"""
from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from models.orm import Account, BrowserProfile
from routers import automation, automation_ws
from services.automation.core import totp_rebind_ops
from services.automation.core.totp_rebind_ops import (
    _extract_setup_key,
    _load_pending_new_secret,
    clear_pending_totp_rebinds,
    rebind_totp_sync,
)
from services.automation.job_manager import automation_job_manager
from services.automation.types import AutomationResult, ErrorCode, StepTracker
from services.page_inspector import (
    PageTabSnapshot,
    classify_browser_tabs,
    classify_tab_state,
)
from services.totp_guard import is_valid_totp_key, normalize_totp_key

OLD_KEY = "NBSWY3DPEHPK3PXP"
NEW_KEY = "MFRGGZDFMZTWQ2LK"
TEST_PASSWORD = "pw-for-test-123"


def _spaced(key: str) -> str:
    return " ".join(key[i : i + 4] for i in range(0, len(key), 4))


@pytest.fixture(autouse=True)
def _clean_state():
    automation_job_manager.clear()
    clear_pending_totp_rebinds()
    yield
    automation_job_manager.clear()
    clear_pending_totp_rebinds()


@pytest.fixture
def fast_rebind(monkeypatch):
    """压缩流程中的等待与节流，保证状态机测试快速且确定性。"""
    monkeypatch.setattr(totp_rebind_ops, "_sleep_cancellable", lambda seconds, cancel_token=None: None)
    monkeypatch.setattr(totp_rebind_ops, "wait_page_stable", lambda page, **kwargs: True)
    monkeypatch.setattr(totp_rebind_ops, "_page_text_snapshot", lambda page: (page.url, page.html, page.text))
    monkeypatch.setattr(totp_rebind_ops, "POST_SUBMIT_SETTLE_SECONDS", 0.0)
    monkeypatch.setattr(totp_rebind_ops, "SUCCESS_STABILITY_SECONDS", 0.0)
    monkeypatch.setattr(totp_rebind_ops, "ERROR_STABILITY_SECONDS", 0.0)
    monkeypatch.setattr(totp_rebind_ops, "ACTION_RATE_LIMIT_SECONDS", 0.0)
    yield


# ---------------------------------------------------------------------------
# 1. setup key 文本解析
# ---------------------------------------------------------------------------


def test_totp_key_normalization_validation_and_extraction():
    display = _spaced(NEW_KEY)
    assert is_valid_totp_key(display) is True
    assert normalize_totp_key(display) == NEW_KEY
    assert is_valid_totp_key("") is False
    assert is_valid_totp_key("0189-ABCD") is False

    dialog_text = (
        "Change authenticator app\n"
        "1. In the Google Authenticator app tap the + then tap Enter a setup key\n"
        "2. Enter your email address and this key (spaces don't matter):\n"
        f"{display}\n"
        "3. Make sure Time based is selected\n"
        "4. Tap Add to finish\n"
        "Back\nCancel\nNext"
    )
    assert _extract_setup_key(dialog_text) == NEW_KEY
    # QR 页文案中不应误识别出密钥
    qr_text = (
        "Change authenticator app\n"
        "In the Google Authenticator app tap the +\n"
        "Choose Scan a QR code\n"
        "Can't scan it?\nCancel\nNext"
    )
    assert _extract_setup_key(qr_text) == ""


def test_extract_setup_key_ignores_google_footer_concatenated_text():
    """Google 安全设置页页脚 "PrivacyTermsHelpAbout" 不能被当成 setup key。"""
    page_text = (
        "Security & sign-in\n"
        "2-Step Verification\n"
        "On since Mar 7\n"
        "Authenticator\n"
        "Added Jun 14\n"
        "Recovery contacts\n"
        "Search Google Account\n"
        "Get help\n"
        "PrivacyTermsHelpAbout\n"
    )
    assert _extract_setup_key(page_text) == ""


# ---------------------------------------------------------------------------
# 2. 换绑核心状态机（fake page）
# ---------------------------------------------------------------------------


class _FakeElement:
    def __init__(self, on_click=None, on_input=None):
        self._on_click = on_click
        self._on_input = on_input
        self.value = ""

    def clear(self):
        self.value = ""

    def input(self, text: str):
        self.value = text
        if self._on_input:
            self._on_input(text)

    def click(self):
        if self._on_click:
            self._on_click()
        return True


class _FakeRebindPage:
    """模拟 Google Account：security → Authenticator → Change → Can't scan it? → 验证码 → 成功。"""

    def __init__(
        self,
        *,
        new_key: str = NEW_KEY,
        old_key: str = OLD_KEY,
        emit_same_key_first: bool = False,
        always_same_key: bool = False,
        reject_verify_times: int = 0,
        reject_mode: str = "generic",
        captcha_on: str = "",
        stale_error_on_success: bool = False,
    ):
        self.new_key = new_key
        self.old_key = old_key
        self.emit_same_key_first = emit_same_key_first
        self.always_same_key = always_same_key
        self.reject_verify_times = reject_verify_times
        self.reject_mode = reject_mode
        self.captcha_on = captcha_on
        self.stale_error_on_success = stale_error_on_success

        self.state = "security"
        self.url = ""
        self.html = ""
        self.text = ""
        self.has_dialog = False
        self.dialog_text = ""
        self.button_marker = ""
        self.entry_marked = False
        self.verify_clicks = 0
        self.typed_code = ""
        self._setup_opens = 0
        self._code_el = _FakeElement(on_input=lambda value: setattr(self, "typed_code", value))
        self._apply_state("security")

    def _apply_state(self, state: str, *, key: str | None = None):
        self.state = state
        if state == "security":
            self.url = "https://myaccount.google.com/security?hl=en"
            self.has_dialog = False
            self.dialog_text = ""
            self.html = "<div>Security & sign-in</div>"
            self.text = (
                "Google Account\nSecurity & sign-in\n"
                "2-Step Verification\nOn since Mar 15\n"
                "Authenticator\nAdded Jul 19\n"
                "Google prompt\n2 devices\nPasskeys and security keys\n"
                "PrivacyTermsHelpAbout"
            )
        elif state == "authenticator":
            self.url = "https://myaccount.google.com/signinoptions/authenticator?hl=en"
            self.has_dialog = False
            self.dialog_text = ""
            self.html = "<div>Authenticator app</div>"
            self.text = (
                "Google Account\nAuthenticator app\nYour authenticator\n"
                "Authenticator\nAdded 158 days ago\nChange authenticator app"
            )
        elif state == "qr":
            self.url = "https://myaccount.google.com/signinoptions/authenticator?hl=en"
            self.has_dialog = True
            self.html = '<div role="dialog">Change authenticator app</div>'
            self.dialog_text = (
                "Change authenticator app\n"
                "You won't be able to use your old authenticator app for codes or 2-Step Verification "
                "for your Google Account\n"
                "In the Google Authenticator app tap the +\n"
                "Choose Scan a QR code\n"
                "Can't scan it?\n"
                "Cancel\nNext"
            )
            self.text = self.dialog_text
        elif state == "setup":
            self.url = "https://myaccount.google.com/signinoptions/authenticator?hl=en"
            self.has_dialog = True
            spaced = _spaced(key or self.new_key)
            self.html = f'<div role="dialog">{spaced}</div>'
            self.dialog_text = (
                "Change authenticator app\n"
                "1. In the Google Authenticator app tap the + then tap Enter a setup key\n"
                "2. Enter your email address and this key (spaces don't matter):\n"
                f"{spaced}\n"
                "3. Make sure Time based is selected\n"
                "4. Tap Add to finish\n"
                "Back\nCancel\nNext"
            )
            self.text = self.dialog_text
        elif state == "code":
            self.url = "https://myaccount.google.com/signinoptions/authenticator?hl=en"
            self.has_dialog = True
            self.html = (
                '<div role="dialog"><input name="totpPin" autocomplete="one-time-code" maxlength="6"></div>'
            )
            self.dialog_text = (
                "Change authenticator app\n"
                "Enter the 6-digit code you see in the app\n"
                "Back\nCancel\nVerify"
            )
            self.text = self.dialog_text
        elif state == "success":
            self.url = "https://myaccount.google.com/signinoptions/two-step-verification?hl=en"
            self.has_dialog = False
            self.dialog_text = ""
            self.html = "<div>Authenticator app changed</div>"
            self.text = "Authenticator app changed\n2-Step Verification\nYour authenticator"
            if self.stale_error_on_success:
                self.text += "\nWrong code. Try again."
        elif state == "captcha":
            self.url = "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=dummy"
            self.has_dialog = False
            self.dialog_text = ""
            self.html = "<div>reCAPTCHA</div>"
            self.text = "Verify it's you\nreCAPTCHA\nTry again"
        else:  # pragma: no cover - 防御性分支
            raise AssertionError(f"unknown state: {state}")

    def _click_entry(self):
        self.entry_marked = False
        if self.state == "security":
            self._apply_state("authenticator")

    def _press_button(self, marker: str):
        self.button_marker = ""
        if marker == "change" and self.state == "authenticator":
            self._apply_state("qr")
        elif marker == "scan" and self.state == "qr":
            if self.captcha_on == "scan":
                self._apply_state("captcha")
                return
            self._setup_opens += 1
            same = self.always_same_key or (self.emit_same_key_first and self._setup_opens == 1)
            self._apply_state("setup", key=self.old_key if same else self.new_key)
        elif marker == "cancel" and self.state in ("qr", "setup"):
            self._apply_state("authenticator")
        elif marker == "next" and self.state == "setup":
            if self.captcha_on == "next":
                self._apply_state("captcha")
                return
            self._apply_state("code")
        elif marker == "verify" and self.state == "code":
            self.verify_clicks += 1
            if self.verify_clicks <= self.reject_verify_times:
                if self.reject_mode == "wrong_code":
                    self.dialog_text = (
                        "Change authenticator app\nWrong code. Try again.\nBack\nCancel\nVerify"
                    )
                else:
                    self.dialog_text = "Change authenticator app\nSomething went wrong. Try again later."
                self.text = self.dialog_text
                return
            self._apply_state("success")

    def ele(self, selector: str, timeout: float = 0):
        if selector == 'css:[data-accops-rebind-entry="1"]' and self.entry_marked:
            return _FakeElement(on_click=self._click_entry)
        if selector == 'css:[data-accops-rebind-btn="1"]' and self.button_marker:
            marker = self.button_marker
            return _FakeElement(on_click=lambda m=marker: self._press_button(m))
        if selector == 'css:input[data-accops-rebind-code="1"]' and self.state == "code":
            return self._code_el
        return None

    def get(self, url: str):
        if "myaccount.google.com/security" in url:
            self._apply_state("security")

    def run_js(self, script: str):
        if "document.readyState" in script:
            return "complete"
        if "has_dialog: false" in script:
            return {"has_dialog": self.has_dialog, "text": self.dialog_text if self.has_dialog else ""}
        if "data-accops-rebind-entry" in script:
            self.entry_marked = self.state == "security"
            return self.entry_marked
        if "data-accops-rebind-btn" in script:
            marker = ""
            if self.state == "authenticator" and '"change authenticator app"' in script:
                marker = "change"
            elif self.state == "qr" and "can't scan it?" in script:
                marker = "scan"
            elif self.state == "qr" and '"cancel"' in script:
                marker = "cancel"
            elif self.state == "setup" and '"next"' in script:
                marker = "next"
            elif self.state == "setup" and '"cancel"' in script:
                marker = "cancel"
            elif self.state == "code" and '"verify"' in script:
                marker = "verify"
            self.button_marker = marker
            return bool(marker)
        if "HTMLInputElement.prototype" in script:
            match = re.search(r'const target = "([^"]+)"', script)
            if match:
                self.typed_code = match.group(1)
                self._code_el.value = self.typed_code
            return bool(self.typed_code)
        if "data-accops-rebind-code" in script:
            return self.state == "code"
        return None


def _assert_no_secret_leak(steps: list[dict], result: AutomationResult, code: str = "") -> None:
    dump = json.dumps(
        {
            "steps": steps,
            "extra": result.extra,
            "public": result.to_dict(),
            "message": result.message,
        },
        ensure_ascii=False,
    )
    assert normalize_totp_key(NEW_KEY) not in dump
    assert normalize_totp_key(OLD_KEY) not in dump
    assert _spaced(NEW_KEY) not in dump
    if code:
        assert code not in dump
    assert "new_totp_secret" not in dump


def test_rebind_totp_full_flow_success_returns_new_secret_only_in_private(fast_rebind):
    page = _FakeRebindPage()
    steps: list[dict] = []
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=42,
        on_step=steps.append,
    )

    assert result.success is True
    assert page.verify_clicks == 1
    assert len(page.typed_code) == 6 and page.typed_code.isdigit()
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)
    assert result.private["new_totp_secret"] != normalize_totp_key(OLD_KEY)
    assert [s.get("status") for s in steps if s.get("type") == "step"][-1] == "ok"
    _assert_no_secret_leak(steps, result, page.typed_code)


def test_rebind_totp_from_chrome_newtab_opens_security_and_succeeds(fast_rebind, monkeypatch):
    """浏览器启动后停在 chrome://newtab/ 时，应先导航到安全设置页，而不是空等超时。"""
    page = _FakeRebindPage()
    page.url = "chrome://newtab/"
    page.html = ""
    page.text = ""
    steps: list[dict] = []
    monkeypatch.setattr(
        totp_rebind_ops,
        "safe_navigate",
        lambda p, url, **kwargs: p.get(url) or True,
    )

    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=50,
        on_step=steps.append,
    )

    assert result.success is True
    assert page.verify_clicks == 1
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)
    assert any(s.get("name") == "打开 Google 安全设置页" for s in steps)
    _assert_no_secret_leak(steps, result)


def test_ensure_ready_extends_deadline_after_slow_login(fast_rebind, monkeypatch):
    """冷登录耗光 timeout 预算后，回到安全设置页仍应继续，而不是误报超时。"""
    import time as _time

    page = _FakeRebindPage()
    page.url = "https://accounts.google.com/v3/signin/identifier?hl=en"
    page.html = '<input id="identifierid" autocomplete="username" type="email">'
    page.text = "Sign in"

    def slow_login(*args, **kwargs):
        _time.sleep(0.25)
        return SimpleNamespace(
            success=True,
            reason="",
            error_code="",
            step="login",
            url="https://gds.google.com/web/recoveryoptions",
            needs_manual=False,
        )

    monkeypatch.setattr(totp_rebind_ops, "login_with_detail", slow_login)
    monkeypatch.setattr(
        totp_rebind_ops, "safe_navigate", lambda p, url, **kwargs: p.get(url) or True
    )

    tracker = StepTracker("rebind-2fa", None)
    result = totp_rebind_ops._ensure_ready_for_rebind(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        totp_secret=OLD_KEY,
        recovery_email="",
        tracker=tracker,
        timeout=0.2,
    )

    assert result is None
    assert page.state == "security"


def test_rebind_totp_supports_new_two_step_verification_url(fast_rebind):
    """新版 Google 两步验证落地页 /two-step-verification/authenticator 应能直接继续换绑。"""
    page = _FakeRebindPage()
    page._apply_state("authenticator")
    page.url = "https://myaccount.google.com/two-step-verification/authenticator?hl=en&rapt=TEST"
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=44,
    )

    assert result.success is True
    assert page.verify_clicks == 1
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)


def test_rebind_totp_same_key_rejected_without_verify(fast_rebind):
    page = _FakeRebindPage(always_same_key=True)
    steps: list[dict] = []
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=43,
        on_step=steps.append,
    )

    assert result.success is False
    assert "相同" in result.message
    assert page.verify_clicks == 0
    assert page.typed_code == ""
    assert result.private == {}
    # 关闭弹窗重开一次，仍相同则拒绝
    assert page._setup_opens == 2
    _assert_no_secret_leak(steps, result)


def test_rebind_totp_same_key_first_then_new_key_on_reopen_succeeds(fast_rebind):
    page = _FakeRebindPage(emit_same_key_first=True)
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=44,
    )

    assert result.success is True
    assert page._setup_opens == 2
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)


def test_rebind_totp_generic_error_fails_without_secret(fast_rebind):
    page = _FakeRebindPage(reject_verify_times=5, reject_mode="generic")
    steps: list[dict] = []
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=45,
        on_step=steps.append,
    )

    assert result.success is False
    assert result.private == {}
    assert "本地旧密钥未改动" in result.message
    assert _load_pending_new_secret("owner@gmail.com", 45, OLD_KEY) == ""
    _assert_no_secret_leak(steps, result)


def test_rebind_totp_wrong_code_retries_once_with_fresh_code(fast_rebind, monkeypatch):
    page = _FakeRebindPage(reject_verify_times=1, reject_mode="wrong_code")
    codes = iter(["111111", "222222"])
    monkeypatch.setattr(totp_rebind_ops, "claim_totp_code", lambda secret, avoid_codes=(): next(codes))

    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=46,
    )

    assert result.success is True
    assert page.verify_clicks == 2
    assert page.typed_code == "222222"
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)


def test_rebind_totp_success_wins_over_stale_wrong_code_text(fast_rebind):
    """成功页残留上一轮 Wrong code 文案，不应吞掉成功结果并丢掉新密钥。"""
    page = _FakeRebindPage(stale_error_on_success=True)
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=51,
    )

    assert result.success is True
    assert result.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)
    assert _load_pending_new_secret("owner@gmail.com", 51, OLD_KEY) == ""


def test_rebind_totp_captcha_before_key_returns_manual_without_secret(fast_rebind):
    page = _FakeRebindPage(captcha_on="scan")
    steps: list[dict] = []
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=47,
        on_step=steps.append,
    )

    assert result.success is False
    assert result.error_code == ErrorCode.CAPTCHA_REQUIRED
    assert result.extra.get("needs_manual") is True
    assert result.extra.get("resume_action") == "rebind-2fa"
    assert result.private == {}
    assert _load_pending_new_secret("owner@gmail.com", 47, OLD_KEY) == ""
    _assert_no_secret_leak(steps, result)


def test_rebind_totp_captcha_after_setup_key_resumes_from_pending(fast_rebind):
    page = _FakeRebindPage(captcha_on="next")
    first = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=48,
    )
    assert first.success is False
    assert first.error_code == ErrorCode.CAPTCHA_REQUIRED
    assert first.extra.get("resume_action") == "rebind-2fa"
    assert first.private == {}
    # setup key 已读取：暂存在进程内 pending cache，供人工验证后续跑
    assert _load_pending_new_secret("owner@gmail.com", 48, OLD_KEY) == normalize_totp_key(NEW_KEY)

    # 模拟人工在远程桌面完成人机验证后，页面停在 6 位验证码输入弹窗
    page._apply_state("code")
    resumed = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret=OLD_KEY,
        account_id=48,
    )
    assert resumed.success is True
    assert resumed.private.get("new_totp_secret") == normalize_totp_key(NEW_KEY)
    assert _load_pending_new_secret("owner@gmail.com", 48, OLD_KEY) == ""


def test_rebind_totp_invalid_old_secret_fails_fast(fast_rebind):
    page = _FakeRebindPage()
    result = rebind_totp_sync(
        page,
        email="owner@gmail.com",
        current_password=TEST_PASSWORD,
        old_totp_secret="",
        account_id=49,
    )
    assert result.success is False
    assert "未配置" in result.message
    assert page.verify_clicks == 0


# ---------------------------------------------------------------------------
# 3. WebSocket / 落库校验
# ---------------------------------------------------------------------------


def _fake_ctx(account_id: int = 42) -> dict:
    return {
        "account_id": account_id,
        "profile_id": 9,
        "email": "owner@gmail.com",
        "password": TEST_PASSWORD,
        "target_password": "",
        "totp_secret": OLD_KEY,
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


def _run_ws_rebind(ws_test_app, action: str = "rebind-2fa") -> list[dict]:
    token = create_access_token({"sub": "admin"})
    messages: list[dict] = []
    with TestClient(ws_test_app) as client, client.websocket_connect(
        f"/api/v1/ws/automation?token={token}"
    ) as ws:
        ws.send_json({"action": action, "account_id": 42, "op_key": action})
        while True:
            msg = ws.receive_json()
            messages.append(msg)
            if msg.get("type") in ("result", "error"):
                break
    return messages


def test_ws_rebind_success_persists_new_secret_and_never_exposes_it(ws_test_app, monkeypatch):
    updates: list[dict] = []
    cookie_calls: list[tuple] = []

    async def fake_run_rebind_totp(
        profile_id,
        email,
        current_password,
        old_totp_secret,
        recovery_email="",
        account_id=None,
        on_step=None,
        cancel_token=None,
    ):
        on_step({"type": "step", "name": "读取新 2FA 密钥", "status": "ok", "message": "已脱敏"})
        result = AutomationResult(
            True,
            f"换绑 2FA 成功: {email}",
            step="verify_totp",
            extra={"email": email},
        )
        result.private["new_totp_secret"] = NEW_KEY
        return result

    monkeypatch.setattr(automation_ws, "_prepare_job_context", lambda account_id, action, data: (_fake_ctx(), None))
    monkeypatch.setattr(automation_ws, "run_rebind_totp", fake_run_rebind_totp)
    monkeypatch.setattr(
        automation_ws,
        "update_account_fields",
        lambda account_id, **fields: updates.append({"account_id": account_id, **fields}),
    )
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda account_id, profile_id: cookie_calls.append((account_id, profile_id)),
    )

    messages = _run_ws_rebind(ws_test_app)
    result_msg = messages[-1]

    assert result_msg["type"] == "result"
    assert result_msg["success"] is True
    assert len(updates) == 1
    assert updates[0]["account_id"] == 42
    assert updates[0]["totp_secret"] == normalize_totp_key(NEW_KEY)
    assert isinstance(updates[0].get("totp_secret_changed_at"), datetime)
    assert cookie_calls == [(42, 9)]
    dump = json.dumps(messages, ensure_ascii=False)
    assert normalize_totp_key(NEW_KEY) not in dump
    assert normalize_totp_key(OLD_KEY) not in dump
    assert "new_totp_secret" not in dump
    assert "private" not in dump


def test_ws_rebind_missing_or_same_new_secret_is_rejected_without_db_update(ws_test_app, monkeypatch):
    updates: list[dict] = []
    cookie_calls: list[tuple] = []

    async def fake_run_rebind_totp(*args, **kwargs):
        # 模拟 runner 误报成功但 private 里没有新密钥
        return AutomationResult(True, "换绑 2FA 成功", step="verify_totp", extra={"email": "owner@gmail.com"})

    monkeypatch.setattr(automation_ws, "_prepare_job_context", lambda account_id, action, data: (_fake_ctx(), None))
    monkeypatch.setattr(automation_ws, "run_rebind_totp", fake_run_rebind_totp)
    monkeypatch.setattr(
        automation_ws,
        "update_account_fields",
        lambda account_id, **fields: updates.append({"account_id": account_id, **fields}),
    )
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda account_id, profile_id: cookie_calls.append((account_id, profile_id)),
    )

    messages = _run_ws_rebind(ws_test_app)
    result_msg = messages[-1]
    assert result_msg["success"] is False
    assert "校验失败" in result_msg["message"]
    assert result_msg["extra"]["needs_manual"] is True
    assert result_msg["extra"]["resume_action"] == "rebind-2fa"
    assert updates == []
    assert cookie_calls == []

    # 候选新密钥与旧密钥相同时同样拒绝落库
    async def fake_same_key(*args, **kwargs):
        res = AutomationResult(True, "换绑 2FA 成功")
        res.private["new_totp_secret"] = OLD_KEY
        return res

    monkeypatch.setattr(automation_ws, "run_rebind_totp", fake_same_key)
    messages = _run_ws_rebind(ws_test_app)
    assert messages[-1]["success"] is False
    assert updates == []
    assert cookie_calls == []


def test_ws_rebind_failure_does_not_update_and_keeps_manual_resume(ws_test_app, monkeypatch):
    updates: list[dict] = []

    async def fake_run_rebind_totp(*args, **kwargs):
        return AutomationResult(
            False,
            "换绑 2FA 过程中触发 Google 人机验证，请在远程桌面完成验证后点击「继续换绑 2FA」",
            step="recaptcha",
            extra={
                "needs_manual": True,
                "current_url": "https://accounts.google.com/v3/signin/challenge/recaptcha",
                "resume_action": "rebind-2fa",
            },
            error_code=ErrorCode.CAPTCHA_REQUIRED,
        )

    monkeypatch.setattr(automation_ws, "_prepare_job_context", lambda account_id, action, data: (_fake_ctx(), None))
    monkeypatch.setattr(automation_ws, "run_rebind_totp", fake_run_rebind_totp)
    monkeypatch.setattr(
        automation_ws,
        "update_account_fields",
        lambda account_id, **fields: updates.append({"account_id": account_id, **fields}),
    )
    monkeypatch.setattr(automation_ws, "save_browser_cookies", lambda *args, **kwargs: updates.append({"cookies": True}))

    messages = _run_ws_rebind(ws_test_app)
    result_msg = messages[-1]
    assert result_msg["success"] is False
    assert result_msg["error_code"] == ErrorCode.CAPTCHA_REQUIRED.value
    assert result_msg["extra"]["resume_action"] == "rebind-2fa"
    assert updates == []
    dump = json.dumps(messages, ensure_ascii=False)
    assert normalize_totp_key(OLD_KEY) not in dump


def test_prepare_job_context_rebind_requires_valid_totp_secret(monkeypatch):
    class _FakeQuery:
        def __init__(self, result):
            self._result = result

        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return self._result if not isinstance(self._result, list) else None

        def all(self):
            if self._result is None:
                return []
            return self._result if isinstance(self._result, list) else [self._result]

    class _FakeDb:
        def __init__(self, account, profiles):
            self._account = account
            self._profiles = profiles

        def query(self, model):
            if model is Account:
                return _FakeQuery(self._account)
            if model is BrowserProfile:
                return _FakeQuery(self._profiles)
            raise AssertionError(f"unexpected model: {model}")

    account = SimpleNamespace(
        id=7,
        email="owner@gmail.com",
        password=TEST_PASSWORD,
        totp_secret="not-valid",
        recovery_email="",
        notes="",
        cookies_json="",
    )
    profile = SimpleNamespace(id=11, account_id=7)

    @contextmanager
    def fake_db_session():
        yield _FakeDb(account, [profile])

    monkeypatch.setattr(automation_ws, "get_db_session", fake_db_session)
    monkeypatch.setattr(automation_ws.browser_manager, "is_running", lambda profile_id: True)

    ctx, err = automation_ws._prepare_job_context(7, "rebind-2fa", {})
    assert ctx is None
    assert err and "2FA 密钥" in err

    account.totp_secret = OLD_KEY
    ctx, err = automation_ws._prepare_job_context(7, "rebind-2fa", {})
    assert err is None
    assert ctx is not None
    assert ctx["totp_secret"] == OLD_KEY
    assert ctx["profile_id"] == 11


# ---------------------------------------------------------------------------
# 4. 页面/流程识别
# ---------------------------------------------------------------------------


def test_page_inspector_classifies_rebind_2fa_flow():
    state = classify_browser_tabs(
        [
            PageTabSnapshot(
                tab_id="R1",
                url="https://myaccount.google.com/signinoptions/authenticator?hl=en",
                title="Authenticator app",
            )
        ],
        profile_id=7,
        account_id=7,
        last_action="rebind-2fa",
        running=True,
    )
    assert state.flow == "totp_rebind"
    assert state.flow_label == "换绑 2FA 流程"
    assert state.stage == "authenticator"
    assert state.recommended_action == "rebind-2fa"
    assert state.recommended_label == "我已完成验证，继续换绑 2FA"
    assert state.can_auto_resume is True

    reauth = classify_tab_state(
        PageTabSnapshot(
            tab_id="R2",
            url=(
                "https://accounts.google.com/v3/signin/challenge/recaptcha?TL=x"
                "&continue=https%3A%2F%2Fmyaccount.google.com%2Fsigninoptions%2Fauthenticator"
            ),
            title="Verify",
        ),
        last_action="rebind-2fa",
    )
    assert reauth.flow == "totp_rebind"
    assert reauth.stage == "recaptcha"
    assert reauth.needs_manual is True

    security = classify_tab_state(
        PageTabSnapshot(tab_id="R3", url="https://myaccount.google.com/security", title="Security"),
        last_action="rebind-2fa",
    )
    assert security.flow == "totp_rebind"
    assert security.stage == "security_hub"

    new_authenticator = classify_tab_state(
        PageTabSnapshot(
            tab_id="R4",
            url="https://myaccount.google.com/two-step-verification/authenticator?hl=en&rapt=x",
            title="Authenticator app",
        ),
        last_action="rebind-2fa",
    )
    assert new_authenticator.flow == "totp_rebind"
    assert new_authenticator.stage == "authenticator"
    assert new_authenticator.can_auto_resume is True
