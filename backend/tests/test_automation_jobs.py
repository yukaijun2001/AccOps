"""服务端自动化任务托管测试：刷新/断连不中断、断线重连恢复进度与显式取消。"""
from __future__ import annotations

import asyncio
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import automation, automation_ws
from services.automation.job_manager import (
    AutomationJobManager,
    automation_job_manager,
    merge_step_event,
)
from services.automation.types import AutomationResult


@pytest.fixture(autouse=True)
def _clean_job_manager():
    automation_job_manager.clear()
    yield
    automation_job_manager.clear()


@pytest.fixture
def ws_test_app():
    app = FastAPI()
    app.include_router(automation.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")
    return app


def _auth_token() -> str:
    return create_access_token({"sub": "admin"})


def _fake_ctx(account_id: int = 42):
    return {
        "account_id": account_id,
        "profile_id": 9,
        "email": "worker@gmail.com",
        "password": "pw",
        "totp_secret": "",
        "recovery_email": "",
        "payment_config": {"country": "US"},
        "verification_url": "",
        "data": {},
    }


def test_ws_disconnect_does_not_cancel_running_job_and_resubscribe_recovers(
    ws_test_app,
    monkeypatch,
):
    """模拟前端刷新页面：WS 断开后任务继续执行，重连 subscribe 可拿全历史快照并继续收实时进度。"""
    state = {"cancelled_seen": False, "release": None, "saved_cookies": False}

    async def fake_payments(
        profile_id,
        account_id,
        config,
        password,
        totp_secret="",
        *,
        target_country="US",
        email="",
        on_step=None,
        cancel_token=None,
    ):
        on_step({"type": "step", "step": 1, "name": "读取当前 Payments Settings", "status": "running", "message": ""})
        on_step({"type": "step", "step": 1, "name": "读取当前 Payments Settings", "status": "ok", "message": "无 profile"})
        on_step({"type": "step", "step": 2, "name": "创建国家资料并提交卡/地址", "status": "running", "message": ""})
        # 等待第一个 WS 断开后继续跑完
        for _ in range(40):
            if cancel_token and cancel_token.is_cancelled:
                state["cancelled_seen"] = True
                return AutomationResult(False, "操作已被取消")
            if state["release"]:
                break
            await asyncio.sleep(0.05)
        on_step({"type": "step", "step": 2, "name": "创建国家资料并提交卡/地址", "status": "ok", "message": "完成"})
        return AutomationResult(True, "Payments 地区已切换为 United States (US)")

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(automation_ws, "run_change_payments_country", fake_payments)
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda account_id, profile_id: state.__setitem__("saved_cookies", True),
    )

    token = _auth_token()
    with TestClient(ws_test_app) as client:
        # 1. 第一个页面发起任务，收到步骤后模拟刷新断开 WS
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws1:
            ws1.send_json({
                "action": "payments-country",
                "account_id": 42,
                "op_key": "payments-country",
            })
            first_msg = ws1.receive_json()
            assert first_msg["type"] == "step"
            assert first_msg["name"] == "读取当前 Payments Settings"
            assert first_msg["account_email"] == "worker@gmail.com"

        # WS1 断开后立刻查 REST：任务仍在运行，未触发取消
        resp = client.get(
            "/api/v1/automation/jobs",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert resp.status_code == 200
        jobs = resp.json()["jobs"]
        assert len(jobs) == 1
        assert jobs[0]["account_id"] == 42
        assert jobs[0]["status"] == "running"
        assert jobs[0]["op_key"] == "payments-country"
        assert state["cancelled_seen"] is False

        # 2. 模拟刷新后页面自动通过 subscribe 接回同一任务
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws2:
            ws2.send_json({
                "action": "subscribe",
                "account_id": 42,
                "job_id": jobs[0]["job_id"],
            })
            snap = ws2.receive_json()
            assert snap["type"] == "snapshot"
            assert snap["status"] == "running"
            assert len(snap["steps"]) >= 1

            # 放行后台任务继续完成
            state["release"] = True

            events = []
            while True:
                msg = ws2.receive_json()
                events.append(msg)
                if msg["type"] == "result":
                    break

            final = events[-1]
            assert final["success"] is True
            assert "United States (US)" in final["message"]

        assert state["cancelled_seen"] is False
        assert state["saved_cookies"] is True

        # 3. 完成后再查 REST，保留终态快照供刚刷新完的页面展示
        done_resp = client.get(
            "/api/v1/automation/jobs",
            headers={"Authorization": f"Bearer {token}"},
        )
        done_jobs = done_resp.json()["jobs"]
        assert len(done_jobs) == 1
        assert done_jobs[0]["status"] == "completed"
        assert done_jobs[0]["result"]["success"] is True


def test_explicit_rest_cancel_aborts_running_job(ws_test_app, monkeypatch):
    """显式调用取消接口仍然可以中止后台任务。"""
    async def fake_long_task(
        profile_id,
        account_id,
        config,
        password,
        totp_secret="",
        *,
        target_country="US",
        email="",
        on_step=None,
        cancel_token=None,
    ):
        on_step({"type": "step", "step": 1, "name": "步骤1", "status": "running", "message": ""})
        for _ in range(100):
            if cancel_token and cancel_token.is_cancelled:
                return AutomationResult(False, "操作已被取消")
            await asyncio.sleep(0.05)
        return AutomationResult(True, "不应到达")

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(automation_ws, "run_change_payments_country", fake_long_task)

    token = _auth_token()
    with TestClient(ws_test_app) as client:
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws:
            ws.send_json({"action": "payments-country", "account_id": 7})
            assert ws.receive_json()["type"] == "step"

        # WS 已断开，但仍可通过 REST 显式取消
        cancel_resp = client.post(
            "/api/v1/automation/jobs/7/cancel",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert cancel_resp.status_code == 200
        assert cancel_resp.json() == {"cancelled": True, "account_id": 7}

        # 等待后台任务收敛到 cancelled
        deadline = time.monotonic() + 3.0
        job = None
        while time.monotonic() < deadline:
            jobs = client.get(
                "/api/v1/automation/jobs",
                headers={"Authorization": f"Bearer {token}"},
            ).json()["jobs"]
            if jobs and jobs[0]["status"] != "running":
                job = jobs[0]
                break
            time.sleep(0.05)
        assert job is not None
        assert job["status"] == "cancelled"


def test_resubscribed_ws_can_still_cancel_running_job(ws_test_app, monkeypatch):
    """页面刷新重连后，在新 WS 上发送 cancel 依然可以取消原后台任务。"""
    async def fake_long_task(
        profile_id,
        account_id,
        config,
        password,
        totp_secret="",
        *,
        target_country="US",
        email="",
        on_step=None,
        cancel_token=None,
    ):
        on_step({"type": "step", "step": 1, "name": "执行中", "status": "running", "message": ""})
        for _ in range(100):
            if cancel_token and cancel_token.is_cancelled:
                return AutomationResult(False, "操作已被取消")
            await asyncio.sleep(0.05)
        return AutomationResult(True, "不应到达")

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(automation_ws, "run_change_payments_country", fake_long_task)

    token = _auth_token()
    with TestClient(ws_test_app) as client:
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws1:
            ws1.send_json({"action": "payments-country", "account_id": 15})
            assert ws1.receive_json()["type"] == "step"

        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws2:
            ws2.send_json({"action": "subscribe", "account_id": 15})
            snap = ws2.receive_json()
            assert snap["type"] == "snapshot"
            assert snap["status"] == "running"
            ws2.send_json({"action": "cancel"})
            while True:
                msg = ws2.receive_json()
                if msg["type"] == "result":
                    assert msg["success"] is False
                    assert "取消" in msg["message"]
                    break


def test_same_action_reattaches_and_different_action_returns_error(ws_test_app, monkeypatch):
    """同一账号任务运行中，重复触发同动作自动接回快照，触发其他动作返回错误且不打断原任务。"""
    gate = {"done": False}

    async def fake_task(
        profile_id,
        account_id,
        config,
        password,
        totp_secret="",
        *,
        target_country="US",
        email="",
        on_step=None,
        cancel_token=None,
    ):
        on_step({"type": "step", "step": 1, "name": "准备中", "status": "running", "message": ""})
        while not gate["done"]:
            await asyncio.sleep(0.05)
        return AutomationResult(True, "完成")

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(automation_ws, "run_change_payments_country", fake_task)
    monkeypatch.setattr(automation_ws, "save_browser_cookies", lambda *args: None)

    token = _auth_token()
    with TestClient(ws_test_app) as client:
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws1:
            ws1.send_json({"action": "payments-country", "account_id": 99})
            assert ws1.receive_json()["type"] == "step"

        # 触发不同动作：返回错误，但原任务不被打断
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws_other:
            ws_other.send_json({"action": "family-create", "account_id": 99})
            err = ws_other.receive_json()
            assert err["type"] == "error"
            assert "已有正在执行的任务" in err["message"]

        # 触发同动作：自动发 snapshot 接回并等到完成
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws_same:
            ws_same.send_json({"action": "payments-country", "account_id": 99})
            snap = ws_same.receive_json()
            assert snap["type"] == "snapshot"
            assert snap["status"] == "running"
            gate["done"] = True
            final = ws_same.receive_json()
            assert final["type"] == "result"
            assert final["success"] is True


def test_merge_step_event_and_retention_pruning():
    steps: list[dict] = []
    merge_step_event(steps, {"type": "step", "step": 1, "name": "A", "status": "running", "message": ""})
    merge_step_event(steps, {"type": "step", "step": 1, "name": "A", "status": "ok", "message": "done"})
    merge_step_event(steps, {"type": "step", "name": "无编号", "status": "info", "message": "m1"})
    merge_step_event(steps, {"type": "step", "name": "无编号2", "status": "ok", "message": "m2"})
    assert len(steps) == 3
    assert steps[0]["status"] == "ok"
    assert steps[1]["name"] == "无编号"
    assert steps[2]["name"] == "无编号2"

    manager = AutomationJobManager(retention_seconds=0.01)

    async def _run():
        async def quick(job):
            await job.send_json({"type": "result", "success": True, "message": "ok", "duration_ms": 1})

        job = manager.start_job(account_id=1, action="login", op_key="login", runner=quick)
        await job._task
        assert len(manager.list_jobs()) == 1
        await asyncio.sleep(0.03)
        assert manager.list_jobs() == []

    asyncio.run(_run())


def test_job_events_and_snapshot_include_account_email():
    """并发任务共用事件通道时，每条结果都必须携带账号标识，避免 toast 串号。"""
    manager = AutomationJobManager(retention_seconds=60.0)

    async def _run():
        async def quick(job):
            await job.send_json({
                "type": "result",
                "success": False,
                "message": "触发人机验证",
                "error_code": "captcha_required",
                "duration_ms": 1,
            })

        job = manager.start_job(
            account_id=7,
            account_email="worker@gmail.com",
            action="login",
            op_key="login",
            runner=quick,
        )
        await job._task

        assert job.result is not None
        assert job.result["account_email"] == "worker@gmail.com"
        snapshot = job.to_snapshot()
        assert snapshot["account_email"] == "worker@gmail.com"
        assert snapshot["result"]["account_email"] == "worker@gmail.com"

    asyncio.run(_run())


def test_clear_account_removes_finished_and_browser_jobs_but_preserves_running_http():
    manager = AutomationJobManager(retention_seconds=60.0)

    async def _run():
        # 1. 已结束的改美区失败快照在关闭浏览器后立即清除，避免刷新/重连复活
        async def failed_payments(job):
            await job.send_json({
                "type": "result",
                "success": False,
                "message": "Google 重验证触发人机验证",
                "error_code": "captcha_required",
                "duration_ms": 100,
            })

        j1 = manager.start_job(
            account_id=18,
            action="payments-country",
            op_key="payments-country",
            runner=failed_payments,
            slot_type="browser",
        )
        await j1._task
        assert len(manager.list_jobs()) == 1
        assert manager.clear_account(18) is True
        assert manager.list_jobs() == []
        assert manager.get_job(18) is None

        # 2. 运行中的浏览器任务被取消并移除快照，且槽位正常释放
        started = asyncio.Event()

        async def long_browser_job(job):
            started.set()
            while not job.cancel_token.is_cancelled:
                await asyncio.sleep(0.02)

        j2 = manager.start_job(
            account_id=19,
            action="payments-country",
            op_key="payments-country",
            runner=long_browser_job,
            slot_type="browser",
        )
        await started.wait()
        assert manager.clear_account(19) is True
        assert j2.cancel_token.is_cancelled is True
        assert manager.get_job(19) is None
        await j2._task
        assert manager._active_slots["browser"] == 0

        # 3. 运行中的纯 HTTP 任务默认保留，不被关闭浏览器误清
        http_started = asyncio.Event()
        http_done = asyncio.Event()

        async def running_http_job(job):
            http_started.set()
            await http_done.wait()
            await job.send_json({"type": "result", "success": True, "message": "ok", "duration_ms": 1})

        j3 = manager.start_job(
            account_id=20,
            action="family-discover",
            op_key="family-discover",
            runner=running_http_job,
            slot_type="http",
        )
        await http_started.wait()
        assert manager.clear_account(20) is False
        assert manager.get_job(20) is j3
        http_done.set()
        await j3._task
        assert manager.clear_account(20) is True
        assert manager.get_job(20) is None

    asyncio.run(_run())


def test_browser_stop_clears_account_automation_job_snapshot(monkeypatch):
    """停止浏览器后，后端自动清理该账号的托管任务快照，刷新页面不再残留旧日志。"""
    from services.browser import BrowserInstance, BrowserManager

    manager = AutomationJobManager(retention_seconds=60.0)
    monkeypatch.setattr(
        "services.automation.job_manager.automation_job_manager",
        manager,
    )

    class _FakePage:
        def quit(self):
            return None

    async def _run():
        async def quick_fail(job):
            await job.send_json({
                "type": "result",
                "success": False,
                "message": "需要人机验证",
                "error_code": "captcha_required",
                "duration_ms": 50,
            })

        job = manager.start_job(
            account_id=18,
            action="payments-country",
            op_key="payments-country",
            runner=quick_fail,
            slot_type="browser",
        )
        await job._task
        assert manager.get_job(18) is not None

        bm = BrowserManager()
        bm._instances[18] = BrowserInstance(
            profile_id=18,
            page=_FakePage(),
            data_dir="",
            account_id=18,
            pid=None,
            port=None,
        )
        await bm.stop(18, auto_clean=False)
        assert manager.get_job(18) is None
        assert manager.list_jobs() == []

    asyncio.run(_run())


def test_browser_stop_preserve_job_when_clear_disabled(monkeypatch):
    """内部流程自动关闭临时浏览器（clear_account_job=False）时不得取消或清空当前任务。"""
    from services.browser import BrowserInstance, BrowserManager

    manager = AutomationJobManager(retention_seconds=60.0)
    monkeypatch.setattr(
        "services.automation.job_manager.automation_job_manager",
        manager,
    )

    class _FakePage:
        def quit(self):
            return None

    async def _run():
        started = asyncio.Event()
        release = asyncio.Event()

        async def swap_job(job):
            started.set()
            await release.wait()
            await job.send_json({
                "type": "result",
                "success": True,
                "message": "换号完成",
                "duration_ms": 10,
            })

        job = manager.start_job(
            account_id=41,
            action="family-swap",
            op_key="family-swap",
            runner=swap_job,
            slot_type="browser",
        )
        await started.wait()

        bm = BrowserManager()
        bm._instances[41] = BrowserInstance(
            profile_id=41,
            page=_FakePage(),
            data_dir="",
            account_id=41,
        )
        await bm.stop(41, auto_clean=False, clear_account_job=False)

        assert job.cancel_token.is_cancelled is False
        assert manager.get_job(41) is job
        release.set()
        await job._task
        assert job.status == "completed"

    asyncio.run(_run())


def test_browser_prune_is_running_and_force_clear_clean_job_snapshots(monkeypatch):
    """僵尸浏览器被 prune / is_running 探测清理或 force_clear_all 强清时，同步清空对应账号任务快照。"""
    import os

    from services.browser import BrowserInstance, BrowserManager

    manager = AutomationJobManager(retention_seconds=60.0)
    monkeypatch.setattr(
        "services.automation.job_manager.automation_job_manager",
        manager,
    )
    monkeypatch.setattr(BrowserManager, "_terminate_pid", staticmethod(lambda pid: True))

    class _AlivePage:
        process_id = os.getpid()

    class _DeadPage:
        process_id = 999_999_999

    async def _run():
        async def quick_fail(job):
            await job.send_json({
                "type": "result",
                "success": False,
                "message": "需要人机验证",
                "error_code": "captcha_required",
                "duration_ms": 20,
            })

        for aid in (101, 102, 103, 104):
            j = manager.start_job(
                account_id=aid,
                action="payments-country",
                op_key="payments-country",
                runner=quick_fail,
                slot_type="browser",
            )
            await j._task

        # 1. prune_dead_instances（从工作线程调用）仅清除死亡实例对应账号的任务，保留存活实例
        bm = BrowserManager()
        bm._instances[1] = BrowserInstance(profile_id=1, page=_AlivePage(), data_dir="", account_id=101)
        bm._instances[2] = BrowserInstance(profile_id=2, page=_DeadPage(), data_dir="", account_id=102)

        pruned = await asyncio.to_thread(bm.prune_dead_instances)
        assert pruned == [2]
        assert manager.get_job(102) is None
        assert manager.get_job(101) is not None

        # 2. is_running 探测到僵尸实例时自动清理该账号任务快照
        bm._instances[3] = BrowserInstance(profile_id=3, page=_DeadPage(), data_dir="", account_id=103)
        assert bm.is_running(3) is False
        assert manager.get_job(103) is None

        # 3. force_clear_all（从工作线程调用）清理存活与死亡实例对应账号任务快照，并安全唤醒订阅者
        started = asyncio.Event()

        async def long_job(job):
            started.set()
            while not job.cancel_token.is_cancelled:
                await asyncio.sleep(0.02)

        j_live = manager.start_job(
            account_id=105,
            action="login",
            op_key="login",
            runner=long_job,
            slot_type="browser",
        )
        await started.wait()
        _snap, _seq, sub_queue = j_live.subscribe()
        bm._instances[4] = BrowserInstance(profile_id=4, page=_DeadPage(), data_dir="", account_id=104)
        bm._instances[5] = BrowserInstance(profile_id=5, page=_AlivePage(), data_dir="", account_id=105)

        result = await asyncio.to_thread(bm.force_clear_all)
        assert result["total"] == 3
        assert manager.get_job(101) is None
        assert manager.get_job(104) is None
        assert manager.get_job(105) is None
        eof = await asyncio.wait_for(sub_queue.get(), timeout=2.0)
        assert eof is None
        await j_live._task

    asyncio.run(_run())


def test_ws_dispatches_close_payments_profile_job(ws_test_app, monkeypatch):
    called: dict = {}
    saved_cookies: list[tuple[int, int]] = []

    async def fake_close_payments_profile(
        profile_id,
        email,
        pwd,
        totp_secret="",
        recovery_email="",
        *,
        account_id=None,
        on_step=None,
        cancel_token=None,
    ):
        called.update(
            {
                "profile_id": profile_id,
                "email": email,
                "pwd": pwd,
                "totp_secret": totp_secret,
                "recovery_email": recovery_email,
                "account_id": account_id,
            }
        )
        on_step({
            "type": "step",
            "step": 1,
            "name": "关闭支付资料",
            "status": "ok",
            "message": "支付资料已关闭",
        })
        return AutomationResult(
            True,
            "支付资料已关闭",
            step="verified",
            extra={"profile_closed": True, "noop": False},
        )

    monkeypatch.setattr(
        automation_ws,
        "_prepare_job_context",
        lambda account_id, action, data: (_fake_ctx(account_id), None),
    )
    monkeypatch.setattr(
        automation_ws,
        "run_close_payments_profile",
        fake_close_payments_profile,
    )
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda account_id, profile_id: saved_cookies.append((account_id, profile_id)),
    )

    token = _auth_token()
    messages: list[dict] = []
    with TestClient(ws_test_app) as client, client.websocket_connect(
        f"/api/v1/ws/automation?token={token}"
    ) as ws:
        ws.send_json({
            "action": "payments-close-profile",
            "account_id": 42,
            "op_key": "payments-close-profile",
        })
        while True:
            message = ws.receive_json()
            messages.append(message)
            if message.get("type") in ("result", "error"):
                break

    assert called == {
        "profile_id": 9,
        "email": "worker@gmail.com",
        "pwd": "pw",
        "totp_secret": "",
        "recovery_email": "",
        "account_id": 42,
    }
    assert saved_cookies == [(42, 9)]
    assert messages[-1]["type"] == "result"
    assert messages[-1]["success"] is True
    assert messages[-1]["extra"]["profile_closed"] is True


def test_prepare_job_context_accepts_close_profile_without_saved_card(monkeypatch):
    from contextlib import contextmanager
    from types import SimpleNamespace

    from models.orm import Account, BrowserProfile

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
            if model is Account:
                return _FakeQuery(account)
            if model is BrowserProfile:
                return _FakeQuery([profile])
            raise AssertionError(f"关闭支付资料不应查询或要求付款配置: {model}")

    account = SimpleNamespace(
        id=7,
        email="owner@gmail.com",
        password="pw",
        totp_secret="",
        recovery_email="",
        notes="",
        cookies_json="",
    )
    profile = SimpleNamespace(id=11, account_id=7)

    @contextmanager
    def fake_db_session():
        yield _FakeDb()

    monkeypatch.setattr(automation_ws, "get_db_session", fake_db_session)
    monkeypatch.setattr(automation_ws.browser_manager, "is_running", lambda profile_id: True)

    ctx, err = automation_ws._prepare_job_context(7, "payments-close-profile", {})

    assert err is None
    assert ctx is not None
    assert ctx["profile_id"] == 11
    assert ctx["payment_config"] is None
    assert ctx["password"] == "pw"
