"""批量登出其他设备：并行调度、人工验证续跑与 REST 接口测试。"""
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import automation, automation_ws
from services.automation.device_signout_batch import (
    DeviceSignoutBatchItem,
    DeviceSignoutBatchJob,
    DeviceSignoutBatchManager,
)
from services.automation.job_manager import automation_job_manager
from services.automation.types import AutomationResult, ErrorCode


def _auth_headers() -> dict[str, str]:
    token = create_access_token({"sub": "admin"})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def api_test_app():
    app = FastAPI()
    app.include_router(automation.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")
    return app


class _FakeQuery:
    def __init__(self, rows):
        self._rows = rows

    def filter(self, *args, **kwargs):
        cond = args[0] if args else None
        right = getattr(cond, "right", None)
        value = getattr(right, "value", None)
        if isinstance(value, int):
            return _FakeQuery([row for row in self._rows if row.id == value])
        if isinstance(value, (list, tuple, set)):
            return _FakeQuery([row for row in self._rows if row.id in value])
        return self

    def all(self):
        return list(self._rows)

    def first(self):
        return self._rows[0] if self._rows else None


class _FakeBrowserManager:
    def __init__(self, limit: int = 2):
        self.limit = limit
        self.running: set[int] = set()
        self.launched: list[int] = []
        self.stopped: list[int] = []
        self.released: list[tuple[int, bool]] = []

    def _get_max_concurrent_browsers(self) -> int:
        return self.limit

    def is_running(self, profile_id: int) -> bool:
        return profile_id in self.running

    async def launch(self, profile, *, headless=None, wait_timeout=0.0, cancel_token=None):
        self.running.add(profile.id)
        self.launched.append(profile.id)

    async def stop(self, profile_id: int, clear_account_job: bool = True):
        self.running.discard(profile_id)
        self.stopped.append(profile_id)

    def acquire_activity(self, profile_id: int, action: str | None = None):
        return None

    def release_activity(self, profile_id: int, needs_manual: bool = False, manual_reason: str = ""):
        self.released.append((profile_id, needs_manual))


def test_device_signout_batch_parallel_bounded_and_manual_retry(monkeypatch):
    """三账号并行、并发受上限约束；人工验证浏览器保留，失败项可在原批次重试。"""
    from services.automation import device_signout_batch as batch_mod

    accounts = {
        account_id: SimpleNamespace(
            id=account_id,
            email=f"user{account_id}@gmail.com",
            password="enc",
            totp_secret="",
            recovery_email="",
        )
        for account_id in (1, 2, 3)
    }
    fake_bm = _FakeBrowserManager(limit=2)
    attempts: dict[int, int] = {}
    active = 0
    max_active = 0
    saved_cookies: list[tuple[int, int]] = []

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(accounts.values())))

    async def fake_signout(
        profile_id,
        email,
        current_password,
        totp_secret="",
        recovery_email="",
        on_step=None,
        cancel_token=None,
    ):
        nonlocal active, max_active
        account_id = profile_id - 100
        attempts[account_id] = attempts.get(account_id, 0) + 1
        active += 1
        max_active = max(max_active, active)
        try:
            if on_step:
                on_step({
                    "type": "step",
                    "step": 1,
                    "name": "打开其他设备",
                    "status": "running",
                    "message": email,
                })
            await asyncio.sleep(0.12)
            if account_id == 2 and attempts[account_id] == 1:
                return AutomationResult(
                    False,
                    "触发 Google reCAPTCHA 人机验证",
                    step="manual",
                    error_code=ErrorCode.MANUAL_VERIFICATION_REQUIRED,
                    extra={"needs_manual": True, "current_url": "https://accounts.google.com"},
                )
            return AutomationResult(
                True,
                "已登出 2 台其他设备，当前会话保持登录",
                extra={"signed_out_count": 2, "current_session_kept": True},
            )
        finally:
            active -= 1

    monkeypatch.setattr(batch_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(batch_mod, "browser_manager", fake_bm)
    monkeypatch.setattr(
        batch_mod,
        "ensure_account_browser_profile",
        lambda account_id: (
            SimpleNamespace(id=100 + account_id, account=accounts[account_id]),
            (100 + account_id) in fake_bm.running,
        ),
    )
    monkeypatch.setattr(batch_mod, "run_signout_other_devices", fake_signout)
    monkeypatch.setattr(
        batch_mod,
        "save_browser_cookies",
        lambda account_id, profile_id: saved_cookies.append((account_id, profile_id)),
    )

    automation_job_manager.clear()
    manager = DeviceSignoutBatchManager()

    async def _run():
        batch = manager.start_batch(account_ids=[1, 2, 3], auto_close_browser=True)
        assert batch._task is not None
        await batch._task
        first = batch.to_snapshot()
        assert sorted(fake_bm.stopped) == [101, 103]
        assert 102 in fake_bm.running

        retried = manager.retry_batch(batch.batch_id, account_ids=[2])
        assert retried is batch
        assert batch._task is not None
        await batch._task
        return first, batch.to_snapshot()

    try:
        first, final = asyncio.run(_run())
    finally:
        automation_job_manager.clear()

    assert max_active == 2
    assert first["status"] == "partial"
    assert [item["status"] for item in first["items"]] == ["success", "failed", "success"]
    assert first["items"][1]["needs_manual"] is True
    assert first["items"][1]["browser_running"] is True
    assert first["items"][0]["signed_out_count"] == 2
    assert first["items"][0]["current_session_kept"] is True
    # 自动启动的三个浏览器里，成功的两个被关闭，人工验证中的账号 2 保留。
    assert (102, True) in fake_bm.released

    assert final["status"] == "completed"
    assert final["success_count"] == 3
    assert final["items"][1]["status"] == "success"
    assert final["items"][1]["needs_manual"] is False
    assert attempts[2] == 2
    assert sorted(saved_cookies) == [(1, 101), (2, 102), (3, 103)]
    assert sorted(fake_bm.stopped) == [101, 102, 103]
    assert 102 not in fake_bm.running


def test_device_signout_batch_rest_endpoints_and_cancel(api_test_app, monkeypatch):
    """REST 启动、查询列表/详情、取消与 404/400 校验。"""
    from services.automation import device_signout_batch as batch_mod

    accounts = {
        account_id: SimpleNamespace(
            id=account_id,
            email=f"rest{account_id}@gmail.com",
            password="enc",
            totp_secret="",
            recovery_email="",
        )
        for account_id in (11, 12)
    }
    fake_bm = _FakeBrowserManager(limit=2)
    fake_bm.running.update({211, 212})

    @contextmanager
    def fake_db_session():
        yield SimpleNamespace(query=lambda model: _FakeQuery(list(accounts.values())))

    async def fake_slow_signout(
        profile_id,
        email,
        current_password,
        totp_secret="",
        recovery_email="",
        on_step=None,
        cancel_token=None,
    ):
        for _ in range(80):
            if cancel_token and cancel_token.is_cancelled:
                return AutomationResult(False, "操作已取消")
            await asyncio.sleep(0.05)
        return AutomationResult(True, "不应到达")

    monkeypatch.setattr(batch_mod, "get_db_session", fake_db_session)
    monkeypatch.setattr(batch_mod, "browser_manager", fake_bm)
    monkeypatch.setattr(
        batch_mod,
        "ensure_account_browser_profile",
        lambda account_id: (
            SimpleNamespace(id=200 + account_id, account=accounts[account_id]),
            True,
        ),
    )
    monkeypatch.setattr(batch_mod, "run_signout_other_devices", fake_slow_signout)
    monkeypatch.setattr(batch_mod, "save_browser_cookies", lambda *args: None)
    batch_mod.device_signout_batch_manager.clear()
    automation_job_manager.clear()

    headers = _auth_headers()
    try:
        with TestClient(api_test_app) as client:
            empty = client.post(
                "/api/v1/automation/signout-others/batch",
                json={"account_ids": []},
                headers=headers,
            )
            assert empty.status_code == 400

            started = client.post(
                "/api/v1/automation/signout-others/batch",
                json={"account_ids": [11, 12]},
                headers=headers,
            )
            assert started.status_code == 200
            batch_id = started.json()["batch_id"]
            assert started.json()["total"] == 2

            listed = client.get("/api/v1/automation/signout-others/batch", headers=headers)
            assert listed.status_code == 200
            assert any(item["batch_id"] == batch_id for item in listed.json()["batches"])

            detail = client.get(
                f"/api/v1/automation/signout-others/batch/{batch_id}",
                headers=headers,
            )
            assert detail.status_code == 200
            assert detail.json()["running_count"] == 2

            cancelled = client.post(
                f"/api/v1/automation/signout-others/batch/{batch_id}/cancel",
                headers=headers,
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["cancelled"] is True

            deadline = time.monotonic() + 4.0
            final = None
            while time.monotonic() < deadline:
                snap = client.get(
                    f"/api/v1/automation/signout-others/batch/{batch_id}",
                    headers=headers,
                ).json()
                if snap["status"] != "running":
                    final = snap
                    break
                time.sleep(0.05)
            assert final is not None
            assert final["status"] == "cancelled"

            missing = client.get(
                "/api/v1/automation/signout-others/batch/not-found",
                headers=headers,
            )
            assert missing.status_code == 404
    finally:
        batch_mod.device_signout_batch_manager.clear()
        automation_job_manager.clear()


def test_device_signout_batch_manager_discards_deleted_account_results():
    """删除账号后：已结束批次立即清理，运行中批次结束后不再回到列表。"""
    manager = DeviceSignoutBatchManager()
    now = time.time()

    def make_batch(batch_id: str, account_ids: list[int], *, running: bool) -> DeviceSignoutBatchJob:
        return DeviceSignoutBatchJob(
            batch_id=batch_id,
            auto_close_browser=True,
            items=[
                DeviceSignoutBatchItem(account_id=account_id, email=f"u{account_id}@example.com")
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
