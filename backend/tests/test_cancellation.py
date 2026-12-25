"""全链路真实取消能力回归测试。

覆盖：
1. CancellationToken 原语（毫秒级唤醒、回调注册/即时触发/注销、线程绑定）
2. page_wait 可中断导航（retry=0 + Page.stopLoading 打断）、safe_ele 切片中断、wait_page_stable 中断
3. httpx.Client 取消关闭回调
4. 底层线程彻底卡死时的宽限期强制收口：释放并发槽位、释放 browser_manager.release_activity、
   发 error_code="cancelled"、不落库且迟到线程返回后不污染状态、可立刻启动新任务
5. discover / google_one_ops / payments_ops / family_ops / oauth / password_batch / swap
   不吞 CancelledError、不触发兜底、不写 failed 或新密码
"""
from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import automation, automation_ws
from services import oauth, page_wait
from services.automation import password_batch as pb_mod
from services.automation import ws_helpers
from services.automation.core import (
    family_ops,
    google_one_ops,
    payments_ops,
)
from services.automation.job_manager import automation_job_manager
from services.automation.orchestrator import swap as swap_mod
from services.automation.types import (
    AutomationResult,
    CancellationToken,
    CancelledError,
    ErrorCode,
    FamilyDiscoverResult,
    bind_cancel_token,
    check_active_cancel,
    get_active_cancel_token,
    register_httpx_client_cancel,
    sleep_active_cancel,
)


@pytest.fixture(autouse=True)
def _clean_managers():
    automation_job_manager.clear()
    pb_mod.password_batch_manager.clear()
    yield
    automation_job_manager.clear()
    pb_mod.password_batch_manager.clear()


@pytest.fixture
def ws_test_app():
    app = FastAPI()
    app.include_router(automation.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")
    return app


def _auth_token() -> str:
    return create_access_token({"sub": "admin"})


def _fake_ctx(account_id: int = 77):
    return {
        "account_id": account_id,
        "profile_id": 15,
        "email": "stuck@gmail.com",
        "password": "old_password",
        "target_password": "NewPassword1234",
        "totp_secret": "",
        "recovery_email": "",
        "saved_cookies": "",
        "payment_config": None,
        "verification_url": "",
        "data": {},
    }


# ---------------------------------------------------------------------------
# 1. CancellationToken & 线程绑定原语
# ---------------------------------------------------------------------------


def test_cancellation_token_sleep_wakes_immediately_on_cancel():
    token = CancellationToken()
    timer = threading.Timer(0.05, token.cancel)
    timer.start()
    started = time.monotonic()
    try:
        with pytest.raises(CancelledError):
            token.sleep(10.0)
    finally:
        timer.cancel()
    assert time.monotonic() - started < 0.8


def test_cancellation_token_callbacks_trigger_remove_and_immediate():
    token = CancellationToken()
    fired: list[str] = []

    unreg_removed = token.add_callback(lambda: fired.append("removed"))
    token.add_callback(lambda: fired.append("kept"))
    unreg_removed()

    token.cancel()
    assert fired == ["kept"]

    # 幂等：重复 cancel 不重复触发
    token.cancel()
    assert fired == ["kept"]

    # 已取消后新注册回调应立即触发
    token.add_callback(lambda: fired.append("late"))
    assert fired == ["kept", "late"]


def test_bind_cancel_token_propagates_nested_scope():
    outer = CancellationToken()
    inner = CancellationToken()
    assert get_active_cancel_token() is None

    with bind_cancel_token(outer):
        assert get_active_cancel_token() is outer
        check_active_cancel()
        with bind_cancel_token(inner):
            assert get_active_cancel_token() is inner
            inner.cancel()
            with pytest.raises(CancelledError):
                check_active_cancel()
            with pytest.raises(CancelledError):
                sleep_active_cancel(5.0)
        assert get_active_cancel_token() is outer
        check_active_cancel()

    assert get_active_cancel_token() is None


# ---------------------------------------------------------------------------
# 2. page_wait & httpx 打断机制
# ---------------------------------------------------------------------------


def test_safe_navigate_uses_retry_zero_and_interrupts_via_cdp_on_cancel():
    token = CancellationToken()
    entered = threading.Event()
    stopped = threading.Event()

    class _HangingPage:
        def __init__(self):
            self._ready_state = "loading"
            self.get_kwargs: dict = {}
            self.cdp_calls: list[str] = []

        def get(self, url, **kwargs):
            self.get_kwargs = dict(kwargs)
            entered.set()
            # 模拟 DrissionPage 阻塞在等待加载完成，直到 Page.stopLoading 被触发
            stopped.wait(timeout=5.0)

        def _run_cdp(self, cmd, **kwargs):
            self.cdp_calls.append(cmd)
            if cmd == "Page.stopLoading":
                stopped.set()

        def run_js(self, script):
            return "complete"

        @property
        def url(self):
            return "https://myaccount.google.com/"

    page = _HangingPage()

    def _cancel_once_entered():
        entered.wait(timeout=2.0)
        token.cancel()

    canceller = threading.Thread(target=_cancel_once_entered, daemon=True)
    canceller.start()
    started = time.monotonic()
    with bind_cancel_token(token), pytest.raises(CancelledError):
        page_wait.safe_navigate(page, "https://myaccount.google.com/", timeout=15.0)
    canceller.join(timeout=1.0)

    assert time.monotonic() - started < 1.5
    assert page.get_kwargs.get("retry") == 0
    assert page._ready_state == "complete"
    assert "Page.stopLoading" in page.cdp_calls


def test_safe_ele_slices_long_timeout_and_aborts_on_cancel():
    token = CancellationToken()
    timeouts: list[float] = []

    class _SlowElePage:
        def ele(self, selector, timeout=10):
            timeouts.append(float(timeout))
            time.sleep(min(0.05, float(timeout)))
            return None

    timer = threading.Timer(0.12, token.cancel)
    timer.start()
    started = time.monotonic()
    try:
        with bind_cancel_token(token), pytest.raises(CancelledError):
            page_wait.safe_ele(_SlowElePage(), "#missing", timeout=10.0)
    finally:
        timer.cancel()

    assert time.monotonic() - started < 1.0
    assert timeouts and all(t <= 0.5 for t in timeouts)


def test_wait_page_stable_aborts_immediately_on_cancel():
    token = CancellationToken()

    class _LoadingPage:
        def run_js(self, script):
            return "loading"

    timer = threading.Timer(0.06, token.cancel)
    timer.start()
    started = time.monotonic()
    try:
        with bind_cancel_token(token), pytest.raises(CancelledError):
            page_wait.wait_page_stable(_LoadingPage(), timeout=15.0, check_interval=3.0)
    finally:
        timer.cancel()

    assert time.monotonic() - started < 0.8


def test_register_httpx_client_cancel_closes_client_immediately():
    token = CancellationToken()
    closed = threading.Event()

    class _FakeClient:
        def close(self):
            closed.set()

    unregister = register_httpx_client_cancel(_FakeClient(), token)
    try:
        token.cancel()
        assert closed.wait(timeout=1.0) is True
    finally:
        unregister()


# ---------------------------------------------------------------------------
# 3. 核心回归：彻底卡死的同步线程在宽限期内强制收口 + 槽位释放 + 禁脏写
# ---------------------------------------------------------------------------


def test_stuck_worker_thread_force_cancels_releases_slot_and_forbids_dirty_write(
    ws_test_app,
    monkeypatch,
):
    """复现现场问题：即使底层线程完全卡死无视 cancel_token，取消后也必须在宽限期内真正收口。"""
    unblock_hung_thread = threading.Event()
    entered_hung_thread = threading.Event()
    state = {
        "release_calls": [],
        "login_success_writes": 0,
        "late_thread_finished": threading.Event(),
    }

    # 缩短宽限期加速测试
    monkeypatch.setattr(ws_helpers, "DEFAULT_CANCEL_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(automation_ws.browser_manager, "acquire_activity", lambda *a, **kw: None)
    monkeypatch.setattr(
        automation_ws.browser_manager,
        "release_activity",
        lambda profile_id, **kw: state["release_calls"].append((profile_id, kw)),
    )
    monkeypatch.setattr(
        automation_ws,
        "handle_login_success",
        lambda *a, **kw: state.__setitem__("login_success_writes", state["login_success_writes"] + 1),
    )

    run_counter = {"n": 0}

    async def fake_run_auto_login(
        profile_id,
        email,
        password,
        totp_secret="",
        recovery_email="",
        verification_url="",
        on_step=None,
        cancel_token=None,
    ):
        run_counter["n"] += 1
        call_idx = run_counter["n"]
        if call_idx == 1:
            if on_step:
                on_step({
                    "type": "step",
                    "step": 1,
                    "name": "检查已有会话",
                    "status": "running",
                    "message": "myaccount.google.com",
                })

            def _completely_stuck():
                entered_hung_thread.set()
                # 模拟 DrissionPage/底层 socket 死锁，彻底不检查 cancel_token
                unblock_hung_thread.wait(timeout=5.0)
                state["late_thread_finished"].set()
                return AutomationResult(True, "迟到的登录成功")

            return await asyncio.get_running_loop().run_in_executor(None, _completely_stuck)

        return AutomationResult(True, "第二次登录成功")

    monkeypatch.setattr(automation_ws, "run_auto_login", fake_run_auto_login)

    # 限制 browser 槽位为 1，验证强制收口后槽位确实被释放
    monkeypatch.setattr(automation_job_manager, "_browser_limit_override", 1)

    token = _auth_token()
    client = TestClient(ws_test_app)
    received: list[dict] = []

    try:
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws:
            ws.send_json({"action": "login", "account_id": 77})
            # 等卡死线程真正进入阻塞点
            assert entered_hung_thread.wait(timeout=3.0) is True

            # 发 REST 取消请求，验证在宽限期内完成强制收口
            cancel_started = time.monotonic()
            cancel_resp = client.post(
                "/api/v1/automation/jobs/77/cancel",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["cancelled"] is True

            while True:
                msg = ws.receive_json()
                received.append(msg)
                if msg.get("type") == "result":
                    break

            cancel_elapsed = time.monotonic() - cancel_started
            assert cancel_elapsed < 2.0

        result_msg = received[-1]
        assert result_msg["success"] is False
        assert result_msg["error_code"] == ErrorCode.CANCELLED.value

        # 检查服务端快照终态与 cancelling 已复位
        jobs_resp = client.get(
            "/api/v1/automation/jobs",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert jobs_resp.status_code == 200
        jobs = jobs_resp.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["status"] == "cancelled"
        assert jobs[0]["cancelling"] is False
        assert jobs[0]["result"]["error_code"] == ErrorCode.CANCELLED.value

        # release_activity 必须立刻被调用（不能卡住）
        assert len(state["release_calls"]) == 1
        assert state["release_calls"][0][0] == 15
        assert state["release_calls"][0][1]["needs_manual"] is False

        # 放行迟到线程，确认即使它最终返回 success=True，也绝不触发 handle_login_success 脏写
        unblock_hung_thread.set()
        assert state["late_thread_finished"].wait(timeout=2.0) is True
        time.sleep(0.05)
        assert state["login_success_writes"] == 0

        # 槽位已释放：同一账号可立即再次启动新任务并成功完成
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws2:
            ws2.send_json({"action": "login", "account_id": 77})
            msg2 = ws2.receive_json()
            assert msg2["type"] == "result"
            assert msg2["success"] is True
            assert msg2["message"] == "第二次登录成功"
        assert state["login_success_writes"] == 1
    finally:
        unblock_hung_thread.set()
        monkeypatch.setattr(automation_job_manager, "_browser_limit_override", None)


def test_discover_action_cancel_skips_db_sync_and_region_probe(ws_test_app, monkeypatch):
    entered = threading.Event()
    unblock = threading.Event()
    side_effects = {"sync": 0, "sub": 0, "probe": 0}

    monkeypatch.setattr(ws_helpers, "DEFAULT_CANCEL_GRACE_SECONDS", 0.15)
    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )

    @contextmanager
    def _fake_db_session():
        class _Q:
            def filter(self, *a, **kw):
                return self

            def first(self):
                return SimpleNamespace(id=77, cookies_json='{"SID":"ok"}')

        class _DB:
            def query(self, model):
                return _Q()

        yield _DB()

    monkeypatch.setattr(automation_ws, "get_db_session", _fake_db_session)
    monkeypatch.setattr(automation_ws.browser_manager, "acquire_activity", lambda *a, **kw: None)
    monkeypatch.setattr(automation_ws.browser_manager, "release_activity", lambda *a, **kw: None)
    monkeypatch.setattr(
        automation_ws,
        "sync_group_from_discover",
        lambda *a, **kw: side_effects.__setitem__("sync", side_effects["sync"] + 1),
    )
    monkeypatch.setattr(
        automation_ws,
        "save_subscription_status",
        lambda *a, **kw: side_effects.__setitem__("sub", side_effects["sub"] + 1),
    )
    monkeypatch.setattr(
        automation_ws,
        "probe_region_after_cookies_saved",
        lambda *a, **kw: side_effects.__setitem__("probe", side_effects["probe"] + 1),
    )

    async def _slow_discover(*args, cancel_token=None, **kwargs):
        def _block():
            entered.set()
            unblock.wait(timeout=5.0)
            return FamilyDiscoverResult(success=True, has_group=True, role="manager", message="ok")

        return await asyncio.get_running_loop().run_in_executor(None, _block)

    monkeypatch.setattr(automation_ws, "run_discover_family", _slow_discover)

    token = _auth_token()
    client = TestClient(ws_test_app)
    try:
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws:
            ws.send_json({"action": "family-discover", "account_id": 77})
            assert entered.wait(timeout=2.0) is True
            ws.send_json({"action": "cancel", "account_id": 77})
            while True:
                msg = ws.receive_json()
                if msg.get("type") == "result":
                    assert msg["success"] is False
                    assert msg["error_code"] == ErrorCode.CANCELLED.value
                    break
        assert side_effects == {"sync": 0, "sub": 0, "probe": 0}
    finally:
        unblock.set()


# ---------------------------------------------------------------------------
# 4. 核心业务层不吞 CancelledError、不触发兜底、不脏写
# ---------------------------------------------------------------------------


def test_google_one_ops_cancel_during_http_does_not_fallback_to_browser(monkeypatch):
    token = CancellationToken()
    browser_fallback_called = {"count": 0}

    class _FakeG1API:
        def __init__(self, cookies):
            self.cookies = cookies

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def query_family_sharing(self):
            token.cancel()
            raise httpx.ReadError("client closed by cancel")

    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", _FakeG1API)
    monkeypatch.setattr(
        google_one_ops,
        "_enable_family_sharing_via_browser",
        lambda *a, **kw: browser_fallback_called.__setitem__(
            "count", browser_fallback_called["count"] + 1
        ),
    )

    with bind_cancel_token(token), pytest.raises(CancelledError):
        google_one_ops.enable_google_one_family_sharing_by_cookies(
            account_id=1,
            saved_cookies_json=json.dumps({"SID": "sid-value"}),
            profile_id=9,
            page=SimpleNamespace(url="https://one.google.com/settings"),
            cancel_token=token,
        )

    assert browser_fallback_called["count"] == 0


def test_payments_ops_cancel_raises_cancelled_without_recording_failed(monkeypatch):
    token = CancellationToken()
    recorded: list[tuple] = []

    monkeypatch.setattr(
        payments_ops,
        "_record_result",
        lambda account_id, result, extra: recorded.append((account_id, result, extra)),
    )

    def _fake_snapshot(
        page,
        password,
        totp_secret,
        authuser,
        cancel_token,
        email="",
        **kwargs,
    ):
        token.cancel()
        raise CancelledError("操作已被用户取消")

    monkeypatch.setattr(payments_ops, "_settings_snapshot_for", _fake_snapshot)

    config = {
        "cardholder_name": "John Doe",
        "address_line1": "123 Main St",
        "city": "Newark",
        "state": "NJ",
        "postal_code": "07102",
        "card_number": "4111111111111111",
        "card_cvc": "123",
        "expiry_month": 12,
        "expiry_year": 2030,
    }

    with pytest.raises(CancelledError):
        payments_ops.change_payments_country_sync(
            SimpleNamespace(url="https://payments.google.com"),
            config,
            "pwd",
            account_id=88,
            cancel_token=token,
        )

    # 取消绝不能把账号支付资料状态写成 failed
    assert recorded == []


def test_family_ops_cancel_returns_error_code_and_propagates_cancelled_error(monkeypatch):
    token = CancellationToken()
    token.cancel()

    res = family_ops.create_family_group_sync(SimpleNamespace(), cancel_token=token)
    assert res.success is False
    assert res.error_code == ErrorCode.CANCELLED

    live_token = CancellationToken()

    class _CancellingFamilyAPI:
        def __init__(self, cookies):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return None

        def query_status(self):
            live_token.cancel()
            raise CancelledError("操作已被用户取消")

    monkeypatch.setattr(family_ops, "get_profile_id_from_page", lambda page: 5)
    monkeypatch.setattr(family_ops.browser_manager, "get_cookies", lambda pid: {"SID": "abc"})
    monkeypatch.setattr(family_ops, "FamilyAPI", _CancellingFamilyAPI)

    with pytest.raises(CancelledError):
        family_ops.create_family_group_sync(SimpleNamespace(), cancel_token=live_token)


def test_oauth_sync_propagates_cancelled_error():
    token = CancellationToken()
    token.cancel()

    class _DummyPage:
        url = "https://accounts.google.com/o/oauth2/v2/auth"

        def get(self, url, **kwargs):
            pass

        def run_js(self, script):
            return "complete"

    with bind_cancel_token(token), pytest.raises(CancelledError):
        oauth.oauth_sync(_DummyPage(), cancel_token=token)


def test_password_batch_cancel_stuck_task_does_not_update_password(monkeypatch):
    entered = threading.Event()
    unblock = threading.Event()
    db_writes = {"password": 0, "cookies": 0}

    monkeypatch.setattr(ws_helpers, "DEFAULT_CANCEL_GRACE_SECONDS", 0.15)

    fake_account = SimpleNamespace(
        id=501,
        email="pw501@gmail.com",
        password="enc_old_password",
        totp_secret="",
        recovery_email="",
    )

    @contextmanager
    def _fake_db_session():
        class _Q:
            def filter(self, *a, **kw):
                return self

            def all(self):
                return [fake_account]

            def first(self):
                return fake_account

        class _DB:
            def query(self, model):
                return _Q()

        yield _DB()

    monkeypatch.setattr(pb_mod, "get_db_session", _fake_db_session)
    monkeypatch.setattr(pb_mod, "decrypt_field", lambda val: val or "")
    monkeypatch.setattr(
        pb_mod,
        "ensure_account_browser_profile",
        lambda aid: (SimpleNamespace(id=91, account_id=aid), True),
    )
    monkeypatch.setattr(pb_mod.browser_manager, "is_running", lambda pid: True)
    monkeypatch.setattr(pb_mod.browser_manager, "acquire_activity", lambda *a, **kw: None)
    monkeypatch.setattr(pb_mod.browser_manager, "release_activity", lambda *a, **kw: None)
    monkeypatch.setattr(
        pb_mod,
        "update_account_fields",
        lambda *a, **kw: db_writes.__setitem__("password", db_writes["password"] + 1),
    )
    monkeypatch.setattr(
        pb_mod,
        "save_browser_cookies",
        lambda *a, **kw: db_writes.__setitem__("cookies", db_writes["cookies"] + 1),
    )

    async def _stuck_change_password(*args, **kwargs):
        def _block():
            entered.set()
            unblock.wait(timeout=5.0)
            return AutomationResult(True, "迟到的改密成功")

        return await asyncio.get_running_loop().run_in_executor(None, _block)

    monkeypatch.setattr(pb_mod, "run_change_password", _stuck_change_password)

    async def _run():
        batch = pb_mod.password_batch_manager.start_batch(
            account_ids=[501],
            mode="custom",
            new_password="BrandNewPassword99",
            auto_close_browser=False,
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2.0) is True
            ok = await pb_mod.password_batch_manager.cancel_batch(batch.batch_id)
            assert ok is True

            assert batch._task is not None
            await asyncio.wait_for(batch._task, timeout=2.0)

            snap = batch.to_snapshot()
            assert snap["status"] == "cancelled"
            assert snap["items"][0]["status"] == "cancelled"
            assert snap["items"][0]["error_code"] == ErrorCode.CANCELLED.value
            assert db_writes == {"password": 0, "cookies": 0}
        finally:
            unblock.set()

    asyncio.run(_run())


def test_swap_cancel_during_sub_login_aborts_before_accept_and_discover(monkeypatch):
    token = CancellationToken()
    sent_messages: list[dict] = []
    called = {"discover": 0, "save_sub_cookies": 0}
    entered = threading.Event()
    unblock = threading.Event()

    monkeypatch.setattr(ws_helpers, "DEFAULT_CANCEL_GRACE_SECONDS", 0.15)

    class _FakeSink:
        async def send_json(self, payload: dict):
            sent_messages.append(dict(payload))

    monkeypatch.setattr(swap_mod.browser_manager, "is_running", lambda pid: True)
    monkeypatch.setattr(swap_mod.browser_manager, "acquire_activity", lambda *a, **kw: None)
    monkeypatch.setattr(swap_mod.browser_manager, "release_activity", lambda *a, **kw: None)

    async def _noop_stop(pid):
        return None

    monkeypatch.setattr(swap_mod.browser_manager, "stop", _noop_stop)
    monkeypatch.setattr(swap_mod, "sync_group_after_action", lambda *a, **kw: None)
    monkeypatch.setattr(
        swap_mod,
        "save_browser_cookies",
        lambda account_id, pid: (
            called.__setitem__("save_sub_cookies", called["save_sub_cookies"] + 1)
            if account_id == 999
            else None
        ),
    )

    async def _fake_remove(*args, **kwargs):
        return AutomationResult(True, "已移除")

    async def _fake_invite(*args, **kwargs):
        return AutomationResult(True, "已邀请")

    monkeypatch.setattr(swap_mod, "run_remove_family_member", _fake_remove)
    monkeypatch.setattr(swap_mod, "run_send_family_invite", _fake_invite)
    monkeypatch.setattr(
        swap_mod,
        "_swap_batch_load_sub_accounts",
        lambda emails: {
            "sub1@gmail.com": {
                "id": 999,
                "password": "pw",
                "totp_secret": "",
                "recovery_email": "",
                "cookies_json": "",
                "notes": "",
                "profile_id": 44,
            }
        },
    )

    async def _stuck_sub_login(*args, **kwargs):
        def _block():
            entered.set()
            unblock.wait(timeout=5.0)
            return AutomationResult(True, "迟到的子号登录")

        return await asyncio.get_running_loop().run_in_executor(None, _block)

    async def _unexpected_discover(*a, **kw):
        called["discover"] += 1
        return 0

    monkeypatch.setattr(swap_mod, "run_auto_login", _stuck_sub_login)
    monkeypatch.setattr(swap_mod, "_swap_phase_discover_sync", _unexpected_discover)

    async def _run():
        swap_task = asyncio.create_task(
            swap_mod.handle_family_swap(
                ws=_FakeSink(),
                msg_queue=queue.Queue(),
                cancel_token=token,
                profile_id=33,
                account_id=10,
                password="pwd",
                totp_secret="",
                remove_emails=["old@gmail.com"],
                specific_emails=["sub1@gmail.com"],
            )
        )
        try:
            assert await asyncio.to_thread(entered.wait, 2.0) is True
            token.cancel()
            ok = await asyncio.wait_for(swap_task, timeout=2.0)
            assert ok is False
            assert called == {"discover": 0, "save_sub_cookies": 0}
            results = [m for m in sent_messages if m.get("type") == "result"]
            assert len(results) == 1
            assert results[0]["success"] is False
            assert results[0]["error_code"] == ErrorCode.CANCELLED.value
        finally:
            unblock.set()

    asyncio.run(_run())


def test_swap_cancel_mid_invite_aborts_immediately_with_cancelled_code(monkeypatch):
    token = CancellationToken()
    sent_messages: list[dict] = []
    called = {"login_and_accept": 0, "discover": 0, "save_cookies": 0}

    class _FakeSink:
        async def send_json(self, payload: dict):
            sent_messages.append(dict(payload))

    monkeypatch.setattr(swap_mod.browser_manager, "is_running", lambda pid: True)
    monkeypatch.setattr(swap_mod.browser_manager, "acquire_activity", lambda *a, **kw: None)
    monkeypatch.setattr(swap_mod.browser_manager, "release_activity", lambda *a, **kw: None)
    monkeypatch.setattr(swap_mod, "sync_group_after_action", lambda *a, **kw: None)
    monkeypatch.setattr(
        swap_mod,
        "save_browser_cookies",
        lambda *a, **kw: called.__setitem__("save_cookies", called["save_cookies"] + 1),
    )

    async def _fake_remove(*args, **kwargs):
        return AutomationResult(True, "已移除")

    async def _fake_invite(profile_id, email, on_step=None, cancel_token=None):
        token.cancel()
        raise CancelledError("操作已被用户取消")

    async def _unexpected_login_accept(*a, **kw):
        called["login_and_accept"] += 1
        return 0, []

    async def _unexpected_discover(*a, **kw):
        called["discover"] += 1
        return 0

    monkeypatch.setattr(swap_mod, "run_remove_family_member", _fake_remove)
    monkeypatch.setattr(swap_mod, "run_send_family_invite", _fake_invite)
    monkeypatch.setattr(swap_mod, "_swap_phase_login_and_accept", _unexpected_login_accept)
    monkeypatch.setattr(swap_mod, "_swap_phase_discover_sync", _unexpected_discover)

    ok = asyncio.run(
        swap_mod.handle_family_swap(
            ws=_FakeSink(),
            msg_queue=queue.Queue(),
            cancel_token=token,
            profile_id=33,
            account_id=10,
            password="pwd",
            totp_secret="",
            remove_emails=["old@gmail.com"],
            specific_emails=["sub1@gmail.com", "sub2@gmail.com"],
        )
    )

    assert ok is False
    assert called == {"login_and_accept": 0, "discover": 0, "save_cookies": 0}
    results = [m for m in sent_messages if m.get("type") == "result"]
    assert len(results) == 1
    assert results[0]["success"] is False
    assert results[0]["error_code"] == ErrorCode.CANCELLED.value
