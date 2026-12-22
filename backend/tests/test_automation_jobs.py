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
