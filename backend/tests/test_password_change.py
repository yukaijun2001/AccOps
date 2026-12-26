"""单次 / 批量修改 Google 账号密码测试（随机密码生成、改密核心流、批量队列与接口）。"""
from __future__ import annotations

import asyncio
import re
import time
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import automation, automation_ws
from services.automation.core import password_ops
from services.automation.job_manager import automation_job_manager
from services.automation.password_batch import (
    PasswordBatchItem,
    PasswordBatchJob,
    PasswordBatchManager,
    password_batch_manager,
)
from services.automation.types import AutomationResult, ErrorCode
from services.browser import LoginOutcome
from services.password_generator import (
    PASSWORD_DEFAULT_LENGTH,
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    generate_random_password,
    is_alphanumeric_password,
    resolve_target_password,
    validate_new_password,
)

ALNUM_RE = re.compile(r"^[A-Za-z0-9]+$")


@pytest.fixture(autouse=True)
def _clean_managers():
    automation_job_manager.clear()
    password_batch_manager.clear()
    yield
    automation_job_manager.clear()
    password_batch_manager.clear()


# ---------------------------------------------------------------------------
# 1. 随机密码生成与校验
# ---------------------------------------------------------------------------

def test_generate_random_password_charset_and_lengths():
    for length in (PASSWORD_MIN_LENGTH, 10, PASSWORD_DEFAULT_LENGTH, 24, PASSWORD_MAX_LENGTH):
        for _ in range(25):
            pwd = generate_random_password(length)
            assert len(pwd) == length
            assert ALNUM_RE.match(pwd), f"包含非法字符: {pwd}"
            assert is_alphanumeric_password(pwd)
            assert any(c.isupper() for c in pwd)
            assert any(c.islower() for c in pwd)
            assert any(c.isdigit() for c in pwd)


def test_generate_random_password_invalid_length_raises():
    for bad in (0, -4, 7, 65, 128, True, "16"):
        with pytest.raises(ValueError):
            generate_random_password(bad)  # type: ignore[arg-type]


def test_validate_and_resolve_passwords():
    assert validate_new_password("Abcd1234", current_password="OldPassword1") == "Abcd1234"

    with pytest.raises(ValueError, match="不能为空"):
        validate_new_password("")
    with pytest.raises(ValueError, match="空格"):
        validate_new_password(" Abcd1234")
    with pytest.raises(ValueError, match="至少需要 8 位"):
        validate_new_password("Ab12345")
    with pytest.raises(ValueError, match="当前密码相同"):
        validate_new_password("SamePass123", current_password="SamePass123")

    p_each = resolve_target_password("random_each", length=20, current_password="OldPassword1")
    assert len(p_each) == 20 and is_alphanumeric_password(p_each)

    p_shared = resolve_target_password("random_shared", length=12, new_password="CustomShared99")
    assert p_shared == "CustomShared99"

    p_shared_auto = resolve_target_password("random_shared", length=12)
    assert len(p_shared_auto) == 12 and is_alphanumeric_password(p_shared_auto)

    p_custom = resolve_target_password("custom", new_password="MyNewPass2026", current_password="Old12345")
    assert p_custom == "MyNewPass2026"


# ---------------------------------------------------------------------------
# 2. 核心 Google 改密浏览器流程 (password_ops.change_password_sync)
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


class _FakeGooglePasswordPage:
    """模拟 Google 改密完整状态机：
    signinoptions/password -> Verify it's you (Authenticator) -> 改密表单 -> 确认弹窗 -> /security
    """

    def __init__(self, *, reject_text: str = "", start_cold_login: bool = False):
        self.url = "about:blank"
        self.html = ""
        self.text = ""
        self.reject_text = reject_text
        self.start_cold_login = start_cold_login
        self.authenticated = False
        self.reauth_passed = False
        self.dialog_open = False
        self.filled: dict[str, str] = {}
        self.submit_clicked = False
        self.dialog_confirmed = False

    def get(self, url: str):
        if "signinoptions/password" in url:
            if self.start_cold_login and not self.authenticated:
                self.url = "https://accounts.google.com/v3/signin/identifier"
                self.html = '<input id="identifierId">'
                self.text = "Sign in"
            elif not self.reauth_passed:
                # 精确还原老板截图 2 的 Google Authenticator 验证页文本
                self.url = "https://accounts.google.com/v3/signin/challenge/totp?hl=en"
                self.html = '<input id="totpPin" name="totpPin" placeholder="Enter code">'
                self.text = (
                    "Verify it’s you\n"
                    "Get a verification code from the Google Authenticator app\n"
                    "More ways to verify\nNext"
                )
            else:
                self.enter_password_form()
        else:
            self.url = url

    def enter_password_form(self):
        self.reauth_passed = True
        self.url = "https://myaccount.google.com/signinoptions/password?hl=en&rapt=TEST_RAPT"
        self.html = (
            '<form><input type="password" name="password">'
            '<input type="password" name="confirmation_password">'
            '<button type="submit">Change password</button></form>'
        )
        self.text = "Password\nUse at least 8 characters.\nNew password\nConfirm new password\nChange password"

    def ele(self, selector: str, timeout: float = 0):
        if selector == 'css:input[data-accops-pw="new"]':
            return _FakeElement(on_input=lambda v: self.filled.__setitem__("new", v))
        if selector == 'css:input[data-accops-pw="confirm"]':
            return _FakeElement(on_input=lambda v: self.filled.__setitem__("confirm", v))
        if selector == 'css:[data-accops-pw-submit="1"]':
            return _FakeElement(on_click=self._handle_submit)
        if "totpPin" in selector and "challenge/totp" in self.url:
            return _FakeElement()
        return None

    def _handle_submit(self):
        self.submit_clicked = True
        if self.reject_text:
            self.text = f"{self.text}\n{self.reject_text}"
            return
        self.dialog_open = True

    def run_js(self, script: str):
        if "document.readyState" in script:
            return "complete"
        if "data-accops-pw" in script and "querySelectorAll('input')" in script:
            if "signinoptions/password" in self.url and self.reauth_passed:
                return {"ready": True, "count": 2, "roles": ["new", "confirm"]}
            return {"ready": False, "count": 0, "roles": []}
        if "data-accops-pw" in script and "HTMLInputElement.prototype" in script:
            return True
        if "data-accops-pw-submit" in script:
            return "signinoptions/password" in self.url and self.reauth_passed
        if "aria-modal" in script:
            if self.dialog_open:
                self.dialog_open = False
                self.dialog_confirmed = True
                self.url = "https://myaccount.google.com/security?hl=en"
                self.html = "<div>Password changed successfully</div>"
                self.text = "Password changed successfully"
                return True
            return False
        if '[role="alert"]' in script:
            return [self.reject_text] if (self.submit_clicked and self.reject_text) else []
        return None


def test_change_password_sync_totp_reauth_and_dialog_confirm_succeeds(monkeypatch):
    """完整流程：Verify it's you (Google Authenticator) -> 填新密码 -> 确认弹窗 -> 跳转 /security 成功。"""
    page = _FakeGooglePasswordPage()
    totp_called = {"count": 0}

    monkeypatch.setattr(password_ops, "safe_navigate", lambda p, url, **kw: p.get(url) or True)
    monkeypatch.setattr(password_ops, "wait_page_stable", lambda p, **kw: True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(
        password_ops,
        "_page_text_snapshot",
        lambda p: (p.url, p.html, p.text),
    )

    def fake_enter_totp(p, secret, timeout=5):
        totp_called["count"] += 1
        assert secret == "JBSWY3DPEHPK3PXP"
        p.enter_password_form()
        return True

    monkeypatch.setattr(password_ops, "enter_totp", fake_enter_totp)

    steps: list[dict] = []
    res = password_ops.change_password_sync(
        page,
        email="sterling@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
        totp_secret="JBSWY3DPEHPK3PXP",
        on_step=steps.append,
    )

    assert res.success is True
    assert totp_called["count"] == 1
    assert page.filled == {"new": "NewStrongPass8899", "confirm": "NewStrongPass8899"}
    assert page.submit_clicked is True
    assert page.dialog_confirmed is True
    assert res.extra["new_password"] == "NewStrongPass8899"
    assert res.extra["password_length"] == len("NewStrongPass8899")
    # 步骤日志不得泄漏明文密码
    step_dump = str([s for s in steps if s.get("type") == "step"])
    assert "NewStrongPass8899" not in step_dump
    assert "OldPassword123" not in step_dump


def test_change_password_sync_switches_from_dp_to_2fa_and_succeeds(monkeypatch):
    """改密重验证遇到 challenge/dp（带 recaptcha 脚本）时自动点 Try another way -> selection -> 2FA 成功。"""
    page = _FakeGooglePasswordPage()
    actions: list[str] = []

    def fake_navigate(p, url, **kw):
        p.url = "https://accounts.google.com/v3/signin/challenge/dp?TL=pwd1"
        p.html = '<script src="https://www.google.com/recaptcha/enterprise.js"></script>'
        p.text = "Verify it's you 2-Step Verification Open the YouTube app 58 Try another way"
        return True

    def fake_more_ways(p):
        actions.append("more_ways")
        p.url = "https://accounts.google.com/v3/signin/challenge/selection?TL=pwd1"
        p.html = '<script src="https://www.google.com/recaptcha/enterprise.js"></script>'
        p.text = "Choose how you want to sign in: Get a verification code from the Google Authenticator app"
        return True

    def fake_select_auth(p, timeout=2.0):
        actions.append("select_auth")
        p.url = "https://accounts.google.com/v3/signin/challenge/totp?hl=en"
        p.html = '<input id="totpPin" name="totpPin">'
        p.text = "Get a verification code from the Google Authenticator app Enter code"
        return True

    def fake_enter_totp(p, secret, timeout=3):
        actions.append("enter_totp")
        p.enter_password_form()
        return True

    monkeypatch.setattr(password_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(password_ops, "wait_page_stable", lambda p, **kw: True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))
    monkeypatch.setattr(password_ops, "_click_more_ways_to_verify", fake_more_ways)
    monkeypatch.setattr(password_ops, "select_authenticator_option", fake_select_auth)
    monkeypatch.setattr(password_ops, "enter_totp", fake_enter_totp)

    res = password_ops.change_password_sync(
        page,
        email="sterling@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
        totp_secret="JBSWY3DPEHPK3PXP",
    )

    assert res.success is True
    assert actions == ["more_ways", "select_auth", "enter_totp"]


def test_change_password_retries_wrong_totp_with_newly_computed_code(monkeypatch):
    """改密重验证遇到 Wrong code 时，等下一个 TOTP 周期重新计算新验证码重试并成功。"""
    page = _FakeGooglePasswordPage()
    now = {"t": 100.0}
    totp_calls: list[float] = []

    def fake_navigate(p, url, **kw):
        p.url = "https://accounts.google.com/v3/signin/challenge/totp?hl=en"
        p.html = '<input id="totpPin" name="totpPin" placeholder="Enter code">'
        p.text = "Verify it’s you\nGet a verification code from the Google Authenticator app\nEnter code"
        return True

    def fake_sleep(sec, ct=None, **kw):
        now["t"] += max(0.5, sec)

    def fake_enter_totp(p, secret, timeout=3):
        totp_calls.append(now["t"])
        if len(totp_calls) == 1:
            p.text = (
                "Verify it’s you\n"
                "Get a verification code from the Google Authenticator app\n"
                "Wrong code. Try again."
            )
            return True
        p.enter_password_form()
        return True

    monkeypatch.setattr(password_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(password_ops, "wait_page_stable", lambda p, **kw: True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", fake_sleep)
    monkeypatch.setattr(password_ops.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))
    monkeypatch.setattr(password_ops, "enter_totp", fake_enter_totp)

    steps: list[dict] = []
    res = password_ops.change_password_sync(
        page,
        email="sterling@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
        totp_secret="JBSWY3DPEHPK3PXP",
        on_step=steps.append,
    )

    assert res.success is True
    assert len(totp_calls) == 2
    assert totp_calls[1] - totp_calls[0] >= 2.5
    assert any(step.get("name") == "2FA 验证码校验失败" for step in steps)


def test_change_password_wrong_totp_twice_reports_manual_verification(monkeypatch):
    page = _FakeGooglePasswordPage()
    now = {"t": 100.0}
    totp_calls: list[float] = []

    def fake_navigate(p, url, **kw):
        p.url = "https://accounts.google.com/v3/signin/challenge/totp?hl=en"
        p.html = '<input id="totpPin" name="totpPin" placeholder="Enter code">'
        p.text = "Verify it’s you\nGet a verification code from the Google Authenticator app\nEnter code"
        return True

    def fake_sleep(sec, ct=None, **kw):
        now["t"] += max(0.5, sec)

    def fake_enter_totp(p, secret, timeout=3):
        totp_calls.append(now["t"])
        p.text = (
            "Verify it’s you\n"
            "Get a verification code from the Google Authenticator app\n"
            "Wrong code. Try again."
        )
        return True

    monkeypatch.setattr(password_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(password_ops, "wait_page_stable", lambda p, **kw: True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", fake_sleep)
    monkeypatch.setattr(password_ops.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))
    monkeypatch.setattr(password_ops, "enter_totp", fake_enter_totp)

    res = password_ops.change_password_sync(
        page,
        email="sterling@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
        totp_secret="JBSWY3DPEHPK3PXP",
    )

    assert res.success is False
    assert res.error_code == ErrorCode.INVALID_CREDENTIALS
    assert res.extra.get("needs_manual") is True
    assert "已自动改用新验证码重试" in res.message
    assert len(totp_calls) == 2


def test_password_ops_run_js_scripts_all_have_top_level_return(monkeypatch):
    """DrissionPage run_js 会包裹 function(){<script>}，所有 IIFE 必须以 return 开头才能返回值。"""
    scripts: list[str] = []

    class _CapturePage:
        def run_js(self, script: str):
            scripts.append(script)
            if "querySelectorAll('input')" in script:
                return {"ready": True, "count": 2, "roles": ["new", "confirm"]}
            if '[role="alert"]' in script:
                return []
            return True

        def ele(self, selector: str, timeout: float = 0):
            return None

    page = _CapturePage()
    monkeypatch.setattr(password_ops, "safe_ele", lambda *a, **kw: None)

    assert password_ops._inspect_password_form(page)["ready"] is True
    assert password_ops._set_input_value_with_verify(page, "new", "Abcd1234Efgh") is True
    assert password_ops._click_change_password_submit(page) is True
    assert password_ops._click_confirm_dialog_if_present(page) is True
    assert password_ops._read_visible_form_errors(page) == []

    assert len(scripts) >= 5
    for script in scripts:
        assert script.lstrip().startswith("return "), f"missing leading return: {script[:80]!r}"


def test_change_password_sync_reused_password_fails_cleanly(monkeypatch):
    """Google 提示近期使用过该密码时明确失败，不误判成功。"""
    page = _FakeGooglePasswordPage(
        reject_text="You chose a password that you've used before. Choose a different one."
    )
    page.reauth_passed = True

    monkeypatch.setattr(password_ops, "safe_navigate", lambda p, url, **kw: p.get(url) or True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))

    res = password_ops.change_password_sync(
        page,
        email="user@gmail.com",
        current_password="OldPassword123",
        new_password="ReusedPass2026",
    )

    assert res.success is False
    assert "近期已使用过" in res.message
    assert "new_password" not in res.extra


def test_change_password_sync_cold_login_then_change(monkeypatch):
    """未登录浏览器会先自动登录再进入改密页完成改密。"""
    page = _FakeGooglePasswordPage(start_cold_login=True)
    login_called = {"count": 0}

    monkeypatch.setattr(password_ops, "safe_navigate", lambda p, url, **kw: p.get(url) or True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))

    def fake_login(p, email, pwd, totp, rec, **kw):
        login_called["count"] += 1
        p.authenticated = True
        p.reauth_passed = True
        return LoginOutcome(success=True, reason="ok")

    monkeypatch.setattr(password_ops, "login_with_detail", fake_login)

    res = password_ops.change_password_sync(
        page,
        email="cold@gmail.com",
        current_password="OldPassword123",
        new_password="FreshPass9988",
    )

    assert res.success is True
    assert login_called["count"] == 1


def test_change_password_sync_missing_totp_secret_returns_invalid_credentials(monkeypatch):
    """进入 Authenticator 挑战页但无 TOTP 密钥且无其他验证方式时明确提示需人工介入。"""
    page = _FakeGooglePasswordPage()

    monkeypatch.setattr(password_ops, "safe_navigate", lambda p, url, **kw: p.get(url) or True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))
    monkeypatch.setattr(password_ops, "_click_more_ways_to_verify", lambda p: False)

    res = password_ops.change_password_sync(
        page,
        email="no2fa@gmail.com",
        current_password="OldPassword123",
        new_password="FreshPass9988",
        totp_secret="",
    )

    assert res.success is False
    assert res.error_code == ErrorCode.INVALID_CREDENTIALS
    assert res.extra.get("needs_manual") is True


def test_change_password_sync_same_page_toast_confirmation_succeeds(monkeypatch):
    """Google 停留在改密页仅弹出 Password changed successfully 提示时，经 0.8s 确认也视为成功。"""
    page = _FakeGooglePasswordPage()
    page.reauth_passed = True

    def submit_toast():
        page.submit_clicked = True
        page.text = f"{page.text}\nPassword changed successfully"

    page._handle_submit = submit_toast

    fake_now = {"t": 100.0}

    def advance_sleep(sec, ct=None, **kw):
        fake_now["t"] += max(0.5, sec)

    monkeypatch.setattr(password_ops, "safe_navigate", lambda p, url, **kw: p.get(url) or True)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", advance_sleep)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))
    monkeypatch.setattr(password_ops.time, "monotonic", lambda: fake_now["t"])

    res = password_ops.change_password_sync(
        page,
        email="toast@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
    )

    assert res.success is True
    assert res.extra["new_password"] == "NewStrongPass8899"


# ---------------------------------------------------------------------------
# 3. REST / Batch 管理器测试
# ---------------------------------------------------------------------------

@pytest.fixture
def api_test_app():
    app = FastAPI()
    app.include_router(automation.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")
    return app


def _auth_headers() -> dict[str, str]:
    token = create_access_token({"sub": "admin"})
    return {"Authorization": f"Bearer {token}"}


def test_password_generate_endpoint(api_test_app):
    with TestClient(api_test_app) as client:
        resp = client.post(
            "/api/v1/automation/password/generate",
            json={"length": 20, "count": 5},
            headers=_auth_headers(),
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["length"] == 20
        assert len(data["passwords"]) == 5
        assert data["password"] == data["passwords"][0]
        for pwd in data["passwords"]:
            assert len(pwd) == 20
            assert is_alphanumeric_password(pwd)

        bad = client.post(
            "/api/v1/automation/password/generate",
            json={"length": 5, "count": 1},
            headers=_auth_headers(),
        )
        assert bad.status_code == 422


def test_batch_password_manager_random_each_persists_only_successes(monkeypatch):
    """批量 random_each：每账号独立随机生成指定位数，成功落库+清浏览器，失败不覆盖旧密码。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    fake_accounts = {
        1: SimpleNamespace(id=1, email="a@gmail.com", password="OldPasswordA1", totp_secret="SEC1", recovery_email=""),
        2: SimpleNamespace(id=2, email="b@gmail.com", password="OldPasswordB2", totp_secret="SEC2", recovery_email=""),
    }
    running_profiles: set[int] = {101}  # 账号 1 的浏览器原本已运行，不应被自动关闭
    launched: list[int] = []
    stopped: list[int] = []
    updated_fields: dict[int, dict] = {}
    saved_cookies: list[tuple[int, int]] = []

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            # 简单处理 Account.id == X 或 Account.id.in_(...)
            cond = args[0] if args else None
            right = getattr(cond, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                return _FakeQuery([r for r in self._rows if r.id == val])
            if isinstance(val, (list, tuple, set)):
                return _FakeQuery([r for r in self._rows if r.id in val])
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(fake_accounts.values())))

    class _FakeBrowserManager:
        def is_running(self, pid: int) -> bool:
            return pid in running_profiles

        async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
            running_profiles.add(profile.id)
            launched.append(profile.id)

        async def stop(self, profile_id: int):
            running_profiles.discard(profile_id)
            stopped.append(profile_id)

    async def fake_run_change_password(
        profile_id,
        email,
        current_password,
        new_password,
        totp_secret="",
        recovery_email="",
        on_step=None,
        cancel_token=None,
    ):
        if on_step:
            on_step({"type": "step", "step": 1, "name": "提交修改密码", "status": "ok", "message": "done"})
        if email == "b@gmail.com":
            return AutomationResult(
                False,
                "Google 拒绝修改",
                step="submit_password",
                error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                extra={"needs_manual": True},
            )
        return AutomationResult(
            True,
            f"密码修改成功: {email}",
            extra={"new_password": new_password, "password_length": len(new_password)},
        )

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(pb_mod, "browser_manager", _FakeBrowserManager())
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=100 + aid, account=fake_accounts[aid]), (100 + aid) in running_profiles),
    )
    monkeypatch.setattr(pb_mod, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(
        pb_mod,
        "update_account_fields",
        lambda aid, **fields: updated_fields.__setitem__(aid, fields),
    )
    monkeypatch.setattr(
        pb_mod,
        "save_browser_cookies",
        lambda aid, pid: saved_cookies.append((aid, pid)),
    )

    manager = PasswordBatchManager()

    async def _run():
        batch = manager.start_batch(
            account_ids=[1, 2],
            mode="random_each",
            length=18,
            auto_close_browser=True,
        )
        assert batch._task is not None
        await batch._task
        return batch.to_snapshot()

    snap = asyncio.run(_run())

    assert snap["status"] == "partial"
    assert snap["success_count"] == 1
    assert snap["failed_count"] == 1

    item_a, item_b = snap["items"]
    assert item_a["status"] == "success"
    assert len(item_a["new_password"]) == 18
    assert is_alphanumeric_password(item_a["new_password"])
    assert set(updated_fields.keys()) == {1}
    assert updated_fields[1]["password"] == item_a["new_password"]
    assert isinstance(updated_fields[1]["password_changed_at"], datetime)
    assert saved_cookies == [(1, 101)]

    assert item_b["status"] == "failed"
    assert item_b["new_password"] == ""
    assert 2 not in updated_fields

    # 账号 1 浏览器原本就在运行，不拉起也不关闭；账号 2 触发人工验证，自动拉起后保留浏览器等待远程桌面接管
    assert launched == [102]
    assert stopped == []
    assert 101 in running_profiles
    assert 102 in running_profiles
    assert item_b["browser_running"] is True


def test_single_account_manual_failure_keeps_auto_launched_browser_open(monkeypatch):
    """单次改密遇到 needs_manual 失败时，保留本次自动拉起的浏览器方便立即打开 noVNC。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    acct = SimpleNamespace(id=5, email="single@gmail.com", password="OldPassword5", totp_secret="", recovery_email="")
    running_profiles: set[int] = set()
    stopped: list[int] = []

    class _Q:
        def filter(self, *a, **k):
            return self

        def all(self):
            return [acct]

        def first(self):
            return acct

    @contextmanager
    def fake_db():
        yield SimpleNamespace(query=lambda model: _Q())

    class _BM:
        def is_running(self, pid: int) -> bool:
            return pid in running_profiles

        async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
            running_profiles.add(profile.id)

        async def stop(self, profile_id: int):
            running_profiles.discard(profile_id)
            stopped.append(profile_id)

    async def fake_fail(*args, **kwargs):
        return AutomationResult(
            False,
            "触发人机验证",
            error_code=ErrorCode.CAPTCHA_REQUIRED,
            extra={"needs_manual": True},
        )

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db)
    monkeypatch.setattr(pb_mod, "browser_manager", _BM())
    monkeypatch.setattr(pb_mod, "ensure_account_browser_profile", lambda aid: (SimpleNamespace(id=505, account=acct), False))
    monkeypatch.setattr(pb_mod, "run_change_password", fake_fail)

    manager = PasswordBatchManager()

    async def _run():
        batch = manager.start_batch(account_ids=[5], mode="random_each", length=16, auto_close_browser=True)
        await batch._task
        return batch.to_snapshot()

    snap = asyncio.run(_run())
    assert snap["status"] == "failed"
    assert snap["items"][0]["needs_manual"] is True
    assert snap["items"][0]["browser_running"] is True
    assert stopped == []


def test_batch_password_runs_items_in_parallel_bounded_by_browser_limit(monkeypatch):
    """批量改密并行执行，同时运行的账号数不超过系统设置中的浏览器并发上限。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    account_ids = list(range(801, 806))
    accounts = {
        aid: SimpleNamespace(id=aid, email=f"p{aid}@gmail.com", password="enc", totp_secret="", recovery_email="")
        for aid in account_ids
    }
    running_profiles: set[int] = set()
    launched: list[int] = []
    stopped: list[int] = []

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            cond = args[0] if args else None
            right = getattr(cond, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                return _FakeQuery([r for r in self._rows if r.id == val])
            if isinstance(val, (list, tuple, set)):
                return _FakeQuery([r for r in self._rows if r.id in val])
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(accounts.values())))

    class _FakeBrowserManager:
        def _get_max_concurrent_browsers(self) -> int:
            return 2

        def is_running(self, pid: int) -> bool:
            return pid in running_profiles

        async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
            running_profiles.add(profile.id)
            launched.append(profile.id)

        async def stop(self, profile_id: int):
            running_profiles.discard(profile_id)
            stopped.append(profile_id)

    active = 0
    max_active = 0

    async def fake_run_change_password(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
        on_step=None, cancel_token=None,
    ):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            await asyncio.sleep(0.05)
            return AutomationResult(
                True,
                f"密码修改成功: {email}",
                extra={"new_password": new_password, "password_length": len(new_password)},
            )
        finally:
            active -= 1

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(pb_mod, "browser_manager", _FakeBrowserManager())
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=8000 + aid, account=accounts[aid]), (8000 + aid) in running_profiles),
    )
    monkeypatch.setattr(pb_mod, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(pb_mod, "update_account_fields", lambda aid, **fields: None)
    monkeypatch.setattr(pb_mod, "save_browser_cookies", lambda aid, pid: None)
    monkeypatch.setattr(pb_mod.automation_job_manager, "_get_slot_limit", lambda slot_type: 10)

    manager = PasswordBatchManager()

    async def _run():
        batch = manager.start_batch(
            account_ids=account_ids,
            mode="random_shared",
            length=16,
            auto_close_browser=True,
        )
        await batch._task
        return batch.to_snapshot()

    snap = asyncio.run(_run())
    assert snap["status"] == "completed"
    assert snap["success_count"] == len(account_ids)
    assert max_active == 2
    assert sorted(launched) == sorted(8000 + aid for aid in account_ids)
    assert sorted(stopped) == sorted(launched)
    assert running_profiles == set()


def test_retry_password_batch_requeues_failed_item_within_running_batch(monkeypatch):
    """并行批次运行中重试单个失败账号：复用同一批次与已保留浏览器，不打断其他账号。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    accounts = {
        901: SimpleNamespace(id=901, email="slow@gmail.com", password="enc", totp_secret="", recovery_email=""),
        902: SimpleNamespace(id=902, email="manual@gmail.com", password="enc", totp_secret="", recovery_email=""),
    }
    running_profiles: set[int] = set()
    launched: list[int] = []
    stopped: list[int] = []
    attempts: dict[str, int] = {}

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            cond = args[0] if args else None
            right = getattr(cond, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                return _FakeQuery([r for r in self._rows if r.id == val])
            if isinstance(val, (list, tuple, set)):
                return _FakeQuery([r for r in self._rows if r.id in val])
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(accounts.values())))

    class _FakeBrowserManager:
        def _get_max_concurrent_browsers(self) -> int:
            return 3

        def is_running(self, pid: int) -> bool:
            return pid in running_profiles

        async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
            running_profiles.add(profile.id)
            launched.append(profile.id)

        async def stop(self, profile_id: int):
            running_profiles.discard(profile_id)
            stopped.append(profile_id)

    release_slow = asyncio.Event()

    async def fake_run_change_password(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
        on_step=None, cancel_token=None,
    ):
        attempts[email] = attempts.get(email, 0) + 1
        if email == "slow@gmail.com":
            await release_slow.wait()
            return AutomationResult(True, f"密码修改成功: {email}", extra={"new_password": new_password})
        if attempts[email] == 1:
            return AutomationResult(
                False,
                "触发 Google reCAPTCHA 人机验证",
                error_code=ErrorCode.CAPTCHA_REQUIRED,
                extra={"needs_manual": True},
            )
        return AutomationResult(True, f"密码修改成功: {email}", extra={"new_password": new_password})

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(pb_mod, "browser_manager", _FakeBrowserManager())
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=9000 + aid, account=accounts[aid]), (9000 + aid) in running_profiles),
    )
    monkeypatch.setattr(pb_mod, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(pb_mod, "update_account_fields", lambda aid, **fields: None)
    monkeypatch.setattr(pb_mod, "save_browser_cookies", lambda aid, pid: None)
    monkeypatch.setattr(pb_mod.automation_job_manager, "_get_slot_limit", lambda slot_type: 10)

    manager = PasswordBatchManager()

    async def _run():
        batch = manager.start_batch(
            account_ids=[901, 902],
            mode="random_each",
            length=16,
            auto_close_browser=True,
        )
        for _ in range(200):
            snap = batch.to_snapshot()
            items = {i["account_id"]: i for i in snap["items"]}
            if items[902]["status"] == "failed":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("902 did not fail in time")
        assert items[901]["status"] == "running"
        assert items[902]["needs_manual"] is True
        assert items[902]["browser_running"] is True
        assert 9902 in running_profiles

        same = manager.retry_batch(batch.batch_id, account_ids=[902])
        assert same is batch
        assert same.batch_id == batch.batch_id

        for _ in range(200):
            snap = batch.to_snapshot()
            items = {i["account_id"]: i for i in snap["items"]}
            if items[902]["status"] == "success":
                break
            await asyncio.sleep(0.01)
        else:
            raise AssertionError("902 retry did not succeed in time")
        assert items[901]["status"] == "running"

        release_slow.set()
        await batch._task
        return batch.to_snapshot()

    snap = asyncio.run(_run())
    assert snap["status"] == "completed"
    assert snap["success_count"] == 2
    assert attempts == {"slow@gmail.com": 1, "manual@gmail.com": 2}
    assert sorted(launched) == [9901, 9902]
    assert sorted(stopped) == [9901, 9902]
    assert running_profiles == set()


def test_retry_password_batch_revives_finished_batch_in_place(monkeypatch):
    """已结束的批次重试失败账号时，仍在原批次内续跑并保留之前的成功结果。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    accounts = {
        911: SimpleNamespace(id=911, email="done@gmail.com", password="enc", totp_secret="", recovery_email=""),
        912: SimpleNamespace(id=912, email="manual@gmail.com", password="enc", totp_secret="", recovery_email=""),
    }
    running_profiles: set[int] = set()
    attempts: dict[str, int] = {}

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            cond = args[0] if args else None
            right = getattr(cond, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                return _FakeQuery([r for r in self._rows if r.id == val])
            if isinstance(val, (list, tuple, set)):
                return _FakeQuery([r for r in self._rows if r.id in val])
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(accounts.values())))

    class _FakeBrowserManager:
        def _get_max_concurrent_browsers(self) -> int:
            return 2

        def is_running(self, pid: int) -> bool:
            return pid in running_profiles

        async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
            running_profiles.add(profile.id)

        async def stop(self, profile_id: int):
            running_profiles.discard(profile_id)

    async def fake_run_change_password(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
        on_step=None, cancel_token=None,
    ):
        attempts[email] = attempts.get(email, 0) + 1
        if email == "manual@gmail.com" and attempts[email] == 1:
            return AutomationResult(
                False,
                "触发 Google reCAPTCHA 人机验证",
                error_code=ErrorCode.CAPTCHA_REQUIRED,
                extra={"needs_manual": True},
            )
        return AutomationResult(
            True,
            f"密码修改成功: {email}",
            extra={"new_password": new_password},
        )

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(pb_mod, "browser_manager", _FakeBrowserManager())
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=9100 + aid, account=accounts[aid]), (9100 + aid) in running_profiles),
    )
    monkeypatch.setattr(pb_mod, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(pb_mod, "update_account_fields", lambda aid, **fields: None)
    monkeypatch.setattr(pb_mod, "save_browser_cookies", lambda aid, pid: None)
    monkeypatch.setattr(pb_mod.automation_job_manager, "_get_slot_limit", lambda slot_type: 10)

    manager = PasswordBatchManager()

    async def _run():
        batch = manager.start_batch(
            account_ids=[911, 912],
            mode="random_each",
            length=12,
            auto_close_browser=True,
        )
        old_task = batch._task
        old_token = batch.cancel_token
        original_started_at = batch.started_at
        await old_task

        first = batch.to_snapshot()
        first_items = {item["account_id"]: item for item in first["items"]}
        assert first["status"] == "partial"
        assert first["total"] == 2
        assert first_items[911]["status"] == "success"
        assert first_items[912]["status"] == "failed"
        assert first_items[912]["needs_manual"] is True
        completed_password = first_items[911]["new_password"]
        assert len(completed_password) == 12

        revived = manager.retry_batch(batch.batch_id, account_ids=[912])
        assert revived is batch
        assert batch.batch_id == first["batch_id"]
        assert batch.status == "running"
        assert batch.finished_at is None
        assert batch.started_at == original_started_at
        assert batch.cancel_token is not old_token
        assert batch._task is not old_task

        during = batch.to_snapshot()
        during_items = {item["account_id"]: item for item in during["items"]}
        assert during["total"] == 2
        assert during_items[911]["status"] == "success"
        assert during_items[911]["new_password"] == completed_password
        assert during_items[912]["status"] == "pending"
        assert during_items[912]["needs_manual"] is False

        await batch._task
        return batch.batch_id, completed_password, batch.to_snapshot()

    batch_id, completed_password, final = asyncio.run(_run())
    assert final["batch_id"] == batch_id
    assert final["status"] == "completed"
    assert final["total"] == 2
    assert final["success_count"] == 2
    assert final["failed_count"] == 0
    final_items = {item["account_id"]: item for item in final["items"]}
    assert final_items[911]["new_password"] == completed_password
    assert len(final_items[912]["new_password"]) == 12
    assert final_items[912]["new_password"] != completed_password
    assert attempts == {"done@gmail.com": 1, "manual@gmail.com": 2}
    assert running_profiles == set()


def test_ws_change_password_persists_password_on_success(api_test_app, monkeypatch):
    """WebSocket change-password 动作成功后同步保存新密码和 cookies。"""
    saved = {"pw": None, "cookies": False}

    async def fake_run_change_password(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
        on_step=None, cancel_token=None,
    ):
        if on_step:
            on_step({"type": "step", "step": 1, "name": "提交修改密码", "status": "ok", "message": "done"})
        return AutomationResult(True, f"密码修改成功: {email}", extra={"new_password": new_password})

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (
            {
                "account_id": account_id,
                "profile_id": 7,
                "email": "ws@gmail.com",
                "password": "OldPassword1",
                "target_password": "WsNewPass2026",
                "totp_secret": "",
                "recovery_email": "",
                "payment_config": None,
                "verification_url": "",
                "data": dict(data),
            },
            None,
        ),
    )
    monkeypatch.setattr(automation_ws, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(
        automation_ws,
        "update_account_fields",
        lambda aid, **fields: saved.__setitem__(
            "pw",
            (aid, fields.get("password"), fields.get("password_changed_at")),
        ),
    )
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda aid, pid: saved.__setitem__("cookies", True),
    )

    token = create_access_token({"sub": "admin"})
    with (
        TestClient(api_test_app) as client,
        client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws,
    ):
        ws.send_json({
            "action": "change-password",
            "account_id": 11,
            "mode": "custom",
            "new_password": "WsNewPass2026",
        })
        deadline = time.monotonic() + 5.0
        final = None
        while time.monotonic() < deadline:
            msg = ws.receive_json()
            if msg["type"] == "result":
                final = msg
                break
        assert final is not None
        assert final["success"] is True
        assert final["extra"]["new_password"] == "WsNewPass2026"

    assert saved["pw"] is not None
    assert saved["pw"][0] == 11
    assert saved["pw"][1] == "WsNewPass2026"
    assert isinstance(saved["pw"][2], datetime)
    assert saved["cookies"] is True


def test_batch_password_rest_endpoints_and_cancel(api_test_app, monkeypatch):
    """REST 启动批量改密、查询列表/详情与中途取消。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    accts = {
        1: SimpleNamespace(id=1, email="one@gmail.com", password="OldPasswordA1", totp_secret="", recovery_email=""),
        2: SimpleNamespace(id=2, email="two@gmail.com", password="OldPasswordB2", totp_secret="", recovery_email=""),
    }

    class _Q:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            cond = args[0] if args else None
            right = getattr(cond, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                return _Q([r for r in self._rows if r.id == val])
            if isinstance(val, (list, tuple, set)):
                return _Q([r for r in self._rows if r.id in val])
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    @contextmanager
    def fake_db():
        yield SimpleNamespace(query=lambda model: _Q(list(accts.values())))

    class _BM:
        def is_running(self, pid: int) -> bool:
            return True

    async def fake_slow_change(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
        on_step=None, cancel_token=None,
    ):
        for _ in range(80):
            if cancel_token and cancel_token.is_cancelled:
                return AutomationResult(False, "操作已被取消")
            await asyncio.sleep(0.05)
        return AutomationResult(True, "不应到达")

    monkeypatch.setattr(pb_mod, "get_db_session", fake_db)
    monkeypatch.setattr(pb_mod, "browser_manager", _BM())
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=200 + aid, account=accts[aid]), True),
    )
    monkeypatch.setattr(pb_mod, "run_change_password", fake_slow_change)

    headers = _auth_headers()
    with TestClient(api_test_app) as client:
        start = client.post(
            "/api/v1/automation/password/batch",
            json={
                "account_ids": [1, 2],
                "mode": "random_shared",
                "length": 16,
            },
            headers=headers,
        )
        assert start.status_code == 200
        batch_id = start.json()["batch_id"]
        assert start.json()["total"] == 2

        listed = client.get("/api/v1/automation/password/batch", headers=headers)
        assert listed.status_code == 200
        assert any(b["batch_id"] == batch_id for b in listed.json()["batches"])

        cancel = client.post(f"/api/v1/automation/password/batch/{batch_id}/cancel", headers=headers)
        assert cancel.status_code == 200
        assert cancel.json()["cancelled"] is True

        deadline = time.monotonic() + 4.0
        final_snap = None
        while time.monotonic() < deadline:
            detail = client.get(f"/api/v1/automation/password/batch/{batch_id}", headers=headers)
            assert detail.status_code == 200
            snap = detail.json()
            if snap["status"] != "running":
                final_snap = snap
                break
            time.sleep(0.05)

        assert final_snap is not None
        assert final_snap["status"] == "cancelled"
        assert all(item["status"] == "cancelled" for item in final_snap["items"])


def test_rest_single_change_password_persists_password_changed_at(api_test_app, monkeypatch):
    """REST 单次改密接口成功后同步落库 password 与 password_changed_at。"""
    from models.database import get_db

    fake_account = SimpleNamespace(
        id=9,
        email="rest@gmail.com",
        password="OldPass123",
        totp_secret="",
        recovery_email="",
    )
    saved: dict[str, object] = {}

    class _FakeDb:
        def get(self, model, pk):
            return fake_account if pk == 9 else None

        def query(self, model):
            return SimpleNamespace(get=lambda pk: fake_account if pk == 9 else None)

    async def fake_run_change_password(
        profile_id, email, current_password, new_password, totp_secret="", recovery_email="",
    ):
        return AutomationResult(True, f"密码修改成功: {email}", extra={"new_password": new_password})

    class _BM:
        def is_running(self, pid: int) -> bool:
            return True

    api_test_app.dependency_overrides[get_db] = lambda: _FakeDb()
    monkeypatch.setattr(automation, "browser_manager", _BM())
    monkeypatch.setattr(
        automation,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=309, account=fake_account), True),
    )
    monkeypatch.setattr(automation, "run_change_password", fake_run_change_password)
    monkeypatch.setattr(
        automation,
        "update_account_fields",
        lambda aid, **fields: saved.update({"aid": aid, "fields": fields}),
    )
    monkeypatch.setattr(
        automation,
        "save_browser_cookies",
        lambda aid, pid: saved.update({"cookies": (aid, pid)}),
    )

    headers = _auth_headers()
    with TestClient(api_test_app) as client:
        resp = client.post(
            "/api/v1/automation/password/change",
            json={
                "account_id": 9,
                "mode": "custom",
                "new_password": "NewRestPass987",
            },
            headers=headers,
        )
        assert resp.status_code == 200
        assert resp.json()["success"] is True

    assert saved["aid"] == 9
    fields = saved["fields"]
    assert isinstance(fields, dict)
    assert fields["password"] == "NewRestPass987"
    assert isinstance(fields["password_changed_at"], datetime)
    assert saved["cookies"] == (9, 309)


def test_account_new_password_field_after_change_and_in_group_detail(monkeypatch):
    """未改密账号 new_password 为空；改密成功后在账号列表与分组详情均展示新密码。"""
    from contextlib import contextmanager

    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    from sqlalchemy.pool import StaticPool

    from models.orm import Base
    from services import account as account_service_mod
    from services.account import AccountService, update_account_fields
    from services.group import GroupService

    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def fake_get_db_session():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(account_service_mod, "get_db_session", fake_get_db_session)

    with SessionLocal() as db:
        acc_svc = AccountService(db)
        grp_svc = GroupService(db, acc_svc)
        aid = acc_svc.create(email="card@gmail.com", password="InitialPass123")
        gid = grp_svc.create(name="Test Group")
        grp_svc.add_account(gid, aid)
        grp_svc.set_main_account(gid, aid)

        before = acc_svc.get_by_id(aid)
        assert before is not None
        assert before["password"] == "InitialPass123"
        assert before["new_password"] == ""
        assert before["password_changed_at"] is None

    changed_at = datetime(2026, 12, 22, 16, 40, 0, tzinfo=UTC)
    update_account_fields(aid, password="UpdatedPass789", password_changed_at=changed_at)

    with SessionLocal() as db:
        acc_svc = AccountService(db)
        grp_svc = GroupService(db, acc_svc)

        after = acc_svc.get_by_id(aid)
        assert after is not None
        assert after["password"] == "UpdatedPass789"
        assert after["new_password"] == "UpdatedPass789"
        assert after["password_changed_at"] is not None

        flat_rows, total = acc_svc.get_all()
        assert total == 1
        assert flat_rows[0]["new_password"] == "UpdatedPass789"

        grouped = acc_svc.get_grouped()
        assert grouped["accounts"][0]["new_password"] == "UpdatedPass789"

        group_detail = grp_svc.get_with_accounts(gid)
        assert group_detail is not None
        assert group_detail["accounts"][0]["new_password"] == "UpdatedPass789"

        # 编辑备注不清除 new_password
        acc_svc.update(
            account_id=aid,
            email="card@gmail.com",
            password="UpdatedPass789",
            notes="remark",
        )
        edited = acc_svc.get_by_id(aid)
        assert edited is not None
        assert edited["new_password"] == "UpdatedPass789"

        # 手动清空密码同步清除 new_password 与 password_changed_at
        acc_svc.update(
            account_id=aid,
            email="card@gmail.com",
            password="",
            notes="cleared",
        )
        cleared = acc_svc.get_by_id(aid)
        assert cleared is not None
        assert cleared["new_password"] == ""
        assert cleared["password_changed_at"] is None


def test_change_password_sync_resumes_from_password_page_without_clobbering_recaptcha(monkeypatch):
    """手动过完人机验证停在 challenge/pwd 时，续跑改密先走 login_with_detail 续登，不能先 safe_navigate 冲掉状态。"""
    page = _FakeGooglePasswordPage(start_cold_login=True)
    page.url = "https://accounts.google.com/v3/signin/challenge/pwd?TL=after_captcha"
    page.html = "<div>testuser@gmail.com</div><input type='password'>"
    page.text = "Welcome testuser@gmail.com Enter your password"

    events: list[str] = []

    def fake_navigate(p, url, **kw):
        events.append(f"nav:{url}")
        p.get(url)
        return True

    def fake_login(p, email, pwd, totp, rec, **kw):
        events.append(f"login:{p.url}")
        p.authenticated = True
        p.reauth_passed = True
        p.url = "https://myaccount.google.com/"
        p.html = "<meta content='testuser@gmail.com'>"
        p.text = "Welcome"
        return LoginOutcome(success=True, reason="ok")

    monkeypatch.setattr(password_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(password_ops, "login_with_detail", fake_login)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))

    res = password_ops.change_password_sync(
        page,
        email="test.user@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
    )

    assert res.success is True
    assert events[0].startswith("login:https://accounts.google.com/v3/signin/challenge/pwd")
    assert any(ev.startswith("nav:https://myaccount.google.com/signinoptions/password") for ev in events[1:])


def test_change_password_sync_resumes_from_selfie_interstitial_and_changes_password(monkeypatch):
    """停在 Selfie for sign-in 引导页时，续跑改密先续登跳过，再进入改密表单成功改密。"""
    page = _FakeGooglePasswordPage(start_cold_login=True)
    page.url = (
        "https://myaccount.google.com/verification/selfie/precollection"
        "?ef=2&immf=false&hl=en&next=https://accounts.google.com/ServiceLogin&pli=1"
    )
    page.html = "<div>Add a selfie for sign-in testuser@gmail.com Not now</div>"
    page.text = "Add a selfie for sign-in testuser@gmail.com Not now"

    assert password_ops._is_on_myaccount_non_password_url(page.url) is False

    events: list[str] = []

    def fake_navigate(p, url, **kw):
        events.append(f"nav:{url}")
        p.get(url)
        return True

    def fake_login(p, email, pwd, totp, rec, **kw):
        events.append(f"login:{p.url}")
        p.authenticated = True
        p.reauth_passed = True
        p.url = "https://myaccount.google.com/"
        return LoginOutcome(success=True, reason="ok")

    monkeypatch.setattr(password_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(password_ops, "login_with_detail", fake_login)
    monkeypatch.setattr(password_ops, "_sleep_cancellable", lambda sec, ct=None, **kw: None)
    monkeypatch.setattr(password_ops, "_page_text_snapshot", lambda p: (p.url, p.html, p.text))

    res = password_ops.change_password_sync(
        page,
        email="test.user@gmail.com",
        current_password="OldPassword123",
        new_password="NewStrongPass8899",
    )

    assert res.success is True
    assert events[0].startswith("login:https://myaccount.google.com/verification/selfie/precollection")


def test_account_chooser_with_password_query_is_cold_login_not_resumable():
    url = (
        "https://accounts.google.com/v3/signin/accountchooser"
        "?authuser=0"
        "&continue=https://myaccount.google.com/signinoptions/password%3Fhl%3Den"
        "&followup=https://myaccount.google.com/signinoptions/password%3Fhl%3Den"
        "&flowName=GlifWebSignIn&flowEntry=ServiceLogin"
    )
    page = _FakeGooglePasswordPage()
    html = "<div data-identifier='testuser@gmail.com'>Signed out</div>"
    text = "Choose an account\ntestuser@gmail.com\nSigned out"

    assert password_ops._is_resumable_login_page(
        page,
        url,
        html,
        text,
        "test.user@gmail.com",
    ) is False
    assert password_ops._is_cold_login_page(
        url,
        html,
        text,
        "test.user@gmail.com",
    ) is True


def test_retry_password_batch_endpoint_reuses_custom_password_and_guards(api_test_app, monkeypatch):
    """POST /password/batch/{batch_id}/retry 在原批次内沿用密码配置续跑，并校验 404/400/409。"""
    from contextlib import contextmanager

    from services.automation import password_batch as pb_mod

    accounts_map = {
        11: SimpleNamespace(id=11, email="a11@gmail.com", password="enc", totp_secret="", recovery_email=""),
        12: SimpleNamespace(id=12, email="a12@gmail.com", password="enc", totp_secret="", recovery_email=""),
    }

    class _FakeQuery:
        def __init__(self, rows):
            self._rows = rows

        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            return self._rows[0] if self._rows else None

    class _FakeDB:
        def query(self, model):
            return _FakeQuery(list(accounts_map.values()))

    @contextmanager
    def fake_get_db_session():
        yield _FakeDB()

    attempt_calls: list[tuple[str, str]] = []
    persisted: list[tuple[int, str]] = []

    monkeypatch.setattr(pb_mod, "get_db_session", fake_get_db_session)
    monkeypatch.setattr(pb_mod, "decrypt_field", lambda v: "OldPassword123" if v == "enc" else "")
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=500 + aid), True),
    )
    monkeypatch.setattr(pb_mod.browser_manager, "is_running", lambda pid: True)
    monkeypatch.setattr(pb_mod, "save_browser_cookies", lambda aid, pid: None)
    monkeypatch.setattr(
        pb_mod,
        "update_account_fields",
        lambda aid, **fields: persisted.append((aid, fields["password"])),
    )

    # 让第 1 次执行时 11 成功、12 因 reCAPTCHA 失败；第 2 次（retry）12 成功
    async def fake_run_change_password(profile_id, email, current_pwd, new_pwd, totp, rec, **kw):
        attempt_calls.append((email, new_pwd))
        if email == "a12@gmail.com" and len([c for c in attempt_calls if c[0] == "a12@gmail.com"]) == 1:
            return AutomationResult(
                success=False,
                message="触发 Google reCAPTCHA 人机验证",
                error_code=ErrorCode.CAPTCHA_REQUIRED,
                extra={"needs_manual": True},
            )
        return AutomationResult(
            success=True,
            message=f"密码修改成功: {email}",
            extra={"new_password": new_pwd, "password_length": len(new_pwd)},
        )

    monkeypatch.setattr(pb_mod, "run_change_password", fake_run_change_password)

    # 覆盖 _run_single_item 里的按 account_id 查询
    class _ScopedQuery:
        def __init__(self, all_rows):
            self._rows = all_rows
            self._aid: int | None = None

        def filter(self, expr):
            right = getattr(expr, "right", None)
            val = getattr(right, "value", None)
            if isinstance(val, int):
                self._aid = val
            elif isinstance(val, (list, tuple, set)):
                self._rows = [r for r in self._rows if r.id in val]
            return self

        def all(self):
            return list(self._rows)

        def first(self):
            if self._aid is not None:
                return accounts_map.get(self._aid)
            return self._rows[0] if self._rows else None

    class _ScopedDB:
        def query(self, model):
            return _ScopedQuery(list(accounts_map.values()))

    @contextmanager
    def scoped_get_db_session():
        yield _ScopedDB()

    monkeypatch.setattr(pb_mod, "get_db_session", scoped_get_db_session)

    headers = _auth_headers()
    with TestClient(api_test_app) as client:
        # 1. 启动 custom 批次（11 成功、12 失败）
        start_resp = client.post(
            "/api/v1/automation/password/batch",
            json={
                "account_ids": [11, 12],
                "mode": "custom",
                "new_password": "NewRestPass987",
            },
            headers=headers,
        )
        assert start_resp.status_code == 200
        batch_id = start_resp.json()["batch_id"]
        assert "shared_password" not in start_resp.json()

        # 等待原批次结束
        for _ in range(40):
            snap = client.get(f"/api/v1/automation/password/batch/{batch_id}", headers=headers).json()
            if snap["status"] != "running":
                break
            time.sleep(0.02)
        assert snap["status"] == "partial"

        # 2. 对不存在批次返回 404
        resp_404 = client.post("/api/v1/automation/password/batch/missing-id/retry", headers=headers)
        assert resp_404.status_code == 404

        # 3. 重试已成功账号返回 400
        resp_400 = client.post(
            f"/api/v1/automation/password/batch/{batch_id}/retry",
            json={"account_ids": [11]},
            headers=headers,
        )
        assert resp_400.status_code == 400

        # 4. 续跑失败账号 12，沿用原 custom 密码（不传 new_password）
        retry_resp = client.post(
            f"/api/v1/automation/password/batch/{batch_id}/retry",
            json={"account_ids": [12]},
            headers=headers,
        )
        assert retry_resp.status_code == 200
        retry_batch_id = retry_resp.json()["batch_id"]
        assert retry_batch_id == batch_id
        assert retry_resp.json()["mode"] == "custom"
        assert retry_resp.json()["total"] == 2
        assert {item["account_id"] for item in retry_resp.json()["items"]} == {11, 12}
        assert "shared_password" not in retry_resp.json()

        for _ in range(40):
            retry_snap = client.get(f"/api/v1/automation/password/batch/{retry_batch_id}", headers=headers).json()
            if retry_snap["status"] != "running":
                break
            time.sleep(0.02)
        assert retry_snap["status"] == "completed"
        assert retry_snap["total"] == 2
        assert retry_snap["success_count"] == 2
        retry_items = {item["account_id"]: item for item in retry_snap["items"]}
        assert retry_items[11]["status"] == "success"
        assert retry_items[12]["status"] == "success"
        assert retry_items[11]["new_password"] == "NewRestPass987"
        assert retry_items[12]["new_password"] == "NewRestPass987"

    assert persisted == [(11, "NewRestPass987"), (12, "NewRestPass987")]


def test_batch_password_manager_discards_deleted_account_results():
    """删除账号后：已结束批次立即清理，运行中批次结束后不再回到列表。"""
    manager = PasswordBatchManager()
    now = time.time()

    def make_batch(batch_id: str, account_ids: list[int], *, running: bool) -> PasswordBatchJob:
        return PasswordBatchJob(
            batch_id=batch_id,
            mode="random_each",
            password_length=12,
            shared_password="",
            auto_close_browser=True,
            items=[
                PasswordBatchItem(account_id=account_id, email=f"u{account_id}@example.com")
                for account_id in account_ids
            ],
            status="running" if running else "completed",
            finished_at=None if running else now,
        )

    finished = make_batch("finished", [1, 2], running=False)
    partial_running = make_batch("partial-running", [1, 3], running=True)
    all_deleted_running = make_batch("all-deleted-running", [1], running=True)
    unaffected = make_batch("unaffected", [3], running=False)
    for batch in (finished, partial_running, all_deleted_running, unaffected):
        manager._batches[batch.batch_id] = batch

    manager.discard_deleted_accounts([1])

    assert manager._batches.get("finished") is None
    assert manager._batches.get("all-deleted-running") is None
    assert all_deleted_running.cancel_token.is_cancelled is True
    assert manager._batches.get("partial-running") is partial_running
    assert manager._batches.get("unaffected") is unaffected

    partial_running.status = "partial"
    partial_running.finished_at = now
    assert manager.get_batch("partial-running") is None
