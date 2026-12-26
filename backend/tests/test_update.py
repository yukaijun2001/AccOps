"""更新状态接口、状态文件容错和安全更新空闲检查测试。"""

from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import update
from services.update_apply import (
    UpdateNotAvailableError,
    get_update_operation,
    request_update,
)
from services.update_readiness import collect_update_readiness
from services.update_status import get_update_status

DEPLOYED = "a" * 40
LATEST = "b" * 40
CHECKED = "2026-12-25T08:00:00Z"


def _write_status(tmp_path, **overrides):
    payload = {
        "schema": 1,
        "status": "ok",
        "branch": "main",
        "deployed_sha": DEPLOYED,
        "latest_sha": LATEST,
        "update_available": False,
        "checked_at": CHECKED,
        "last_attempt_at": CHECKED,
    }
    payload.update(overrides)
    path = tmp_path / "update-status.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_status_compares_deployed_sha_with_latest(tmp_path, monkeypatch):
    path = _write_status(tmp_path)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(path))
    monkeypatch.delenv("ACCOPS_DEPLOYED_SHA", raising=False)

    assert get_update_status() == {
        "status": "ok",
        "branch": "main",
        "deployed_sha": DEPLOYED,
        "latest_sha": LATEST,
        "update_available": True,
        "checked_at": CHECKED,
        "last_attempt_at": CHECKED,
    }


def test_status_prefers_completed_deployment_record_and_uses_env_as_fallback(tmp_path, monkeypatch):
    path = _write_status(tmp_path)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(path))
    monkeypatch.setenv("ACCOPS_DEPLOYED_SHA", LATEST)

    result = get_update_status()
    assert result["status"] == "ok"
    assert result["deployed_sha"] == DEPLOYED
    assert result["update_available"] is True

    path.unlink()
    fallback = get_update_status()
    assert fallback["status"] == "unknown"
    assert fallback["deployed_sha"] == LATEST
    assert fallback["update_available"] is False


def test_status_missing_or_corrupt_is_unknown_without_error(tmp_path, monkeypatch):
    path = tmp_path / "update-status.json"
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(path))
    monkeypatch.setenv("ACCOPS_DEPLOYED_SHA", DEPLOYED)
    assert get_update_status()["status"] == "unknown"
    assert get_update_status()["deployed_sha"] == DEPLOYED

    path.write_text("{broken", encoding="utf-8")
    result = get_update_status()
    assert result["status"] == "unknown"
    assert result["update_available"] is False
    assert result["latest_sha"] == ""


def test_status_rejects_invalid_sha_and_timestamp(tmp_path, monkeypatch):
    path = _write_status(tmp_path, latest_sha="not-a-sha")
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(path))
    monkeypatch.delenv("ACCOPS_DEPLOYED_SHA", raising=False)
    assert get_update_status()["status"] == "unknown"
    assert get_update_status()["update_available"] is False

    _write_status(tmp_path, checked_at="yesterday")
    assert get_update_status()["status"] == "unknown"


def test_update_status_endpoint_requires_auth_and_disables_cache(tmp_path, monkeypatch):
    path = _write_status(tmp_path)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(path))
    monkeypatch.delenv("ACCOPS_DEPLOYED_SHA", raising=False)

    app = FastAPI()
    app.include_router(update.router, prefix="/api/v1")

    with TestClient(app) as client:
        assert client.get("/api/v1/update/status").status_code in (401, 403)
        token = create_access_token({"sub": "tester"})
        response = client.get(
            "/api/v1/update/status",
            headers={"Authorization": f"Bearer {token}"},
        )

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["update_available"] is True


def test_readiness_aggregates_jobs_batches_browsers_and_manual_wait():
    result = collect_update_readiness(
        automation_jobs=[{"status": "queued"}],
        change_batches=[{"status": "running"}],
        signout_batches=[{"status": "completed"}],
        browser_summary={
            "busy_count": 1,
            "launching_count": 0,
            "waiting_manual_count": 1,
        },
    )
    assert result["busy"] is True
    assert result["reasons"] == [
        "automation_jobs",
        "batch_change",
        "browser_busy",
        "browser_waiting_manual",
    ]
    assert result["counts"] == {
        "active_jobs": 1,
        "active_change_batches": 1,
        "active_signout_batches": 0,
        "busy_browsers": 1,
        "launching_browsers": 0,
        "waiting_manual_browsers": 1,
    }

    idle = collect_update_readiness(
        automation_jobs=[{"status": "completed"}],
        change_batches=[{"status": "partial"}],
        signout_batches=[],
        browser_summary={
            "busy_count": 0,
            "launching_count": 0,
            "waiting_manual_count": 0,
            "idle_count": 2,
        },
    )
    assert idle["busy"] is False
    assert idle["reasons"] == []


def test_readiness_endpoint_only_accepts_loopback(monkeypatch):
    monkeypatch.setattr(
        update,
        "collect_update_readiness",
        lambda: {"busy": False, "reasons": [], "counts": {}},
    )
    app = FastAPI()
    app.include_router(update.readiness_router, prefix="/api/v1")

    with TestClient(app, client=("127.0.0.1", 12345)) as local:
        local_response = local.get("/api/v1/update/readiness")
    with TestClient(app, client=("172.20.0.5", 12345)) as remote:
        remote_response = remote.get("/api/v1/update/readiness")

    assert local_response.status_code == 200
    assert local_response.json()["busy"] is False
    assert remote_response.status_code == 403


def _configure_update_paths(tmp_path, monkeypatch):
    request_path = tmp_path / "update-requests" / "apply-request.json"
    operation_path = tmp_path / "updater" / "update-operation.json"
    monkeypatch.setenv("ACCOPS_UPDATE_REQUEST_PATH", str(request_path))
    monkeypatch.setenv("ACCOPS_UPDATE_OPERATION_PATH", str(operation_path))
    return request_path, operation_path


def _write_operation(path, request_id: str, **overrides):
    payload = {
        "schema": 1,
        "request_id": request_id,
        "status": "running",
        "phase": "applying",
        "target_sha": LATEST,
        "deployed_sha": DEPLOYED,
        "message": "正在重建容器",
        "updated_at": CHECKED,
    }
    payload.update(overrides)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_request_update_writes_host_request_and_tracks_progress(tmp_path, monkeypatch):
    request_path, operation_path = _configure_update_paths(tmp_path, monkeypatch)
    status_path = _write_status(tmp_path, update_available=True)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(status_path))

    queued = request_update()

    assert queued["active"] is True
    assert queued["status"] == "queued"
    assert queued["target_sha"] == LATEST
    request = json.loads(request_path.read_text(encoding="utf-8"))
    assert request == {
        "schema": 1,
        "request_id": queued["request_id"],
        "target_sha": LATEST,
        "requested_at": queued["updated_at"],
    }
    assert get_update_operation()["status"] == "queued"

    _write_operation(operation_path, queued["request_id"])
    running = get_update_operation(queued["request_id"])
    assert running["active"] is True
    assert running["status"] == "running"
    assert running["message"] == "正在重建容器"

    _write_operation(
        operation_path,
        queued["request_id"],
        status="completed",
        phase="completed",
        deployed_sha=LATEST,
        message="更新完成",
    )
    completed = get_update_operation(queued["request_id"])
    assert completed == {
        "active": False,
        "status": "completed",
        "phase": "completed",
        "request_id": queued["request_id"],
        "target_sha": LATEST,
        "deployed_sha": LATEST,
        "message": "更新完成",
        "updated_at": CHECKED,
    }
    assert get_update_operation("f" * 32)["status"] == "idle"


def test_request_update_rejects_when_no_update_available(tmp_path, monkeypatch):
    request_path, _operation_path = _configure_update_paths(tmp_path, monkeypatch)
    status_path = _write_status(tmp_path, latest_sha=DEPLOYED, update_available=False)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(status_path))

    try:
        request_update()
    except UpdateNotAvailableError:
        pass
    else:
        raise AssertionError("expected UpdateNotAvailableError")

    assert not request_path.exists()


def test_update_apply_endpoint_queues_once_and_reports_progress(tmp_path, monkeypatch):
    request_path, operation_path = _configure_update_paths(tmp_path, monkeypatch)
    status_path = _write_status(tmp_path, update_available=True)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(status_path))
    monkeypatch.setattr(
        update,
        "collect_update_readiness",
        lambda: {"busy": False, "reasons": [], "counts": {}},
    )

    app = FastAPI()
    app.include_router(update.router, prefix="/api/v1")
    token = create_access_token({"sub": "tester"})
    headers = {"Authorization": f"Bearer {token}"}

    with TestClient(app) as client:
        assert client.post("/api/v1/update/apply").status_code in (401, 403)
        first = client.post("/api/v1/update/apply", headers=headers)
        second = client.post("/api/v1/update/apply", headers=headers)

        assert first.status_code == 200
        assert first.headers["cache-control"] == "no-store"
        assert first.json()["status"] == "queued"
        assert second.json()["request_id"] == first.json()["request_id"]
        assert request_path.exists()

        request_id = first.json()["request_id"]
        _write_operation(
            operation_path,
            request_id,
            status="completed",
            phase="completed",
            deployed_sha=LATEST,
            message="更新完成，页面即将自动刷新",
        )
        progress = client.get(
            "/api/v1/update/operation",
            params={"request_id": request_id},
            headers=headers,
        )
        assert progress.status_code == 200
        assert progress.headers["cache-control"] == "no-store"
        assert progress.json()["status"] == "completed"


def test_update_apply_is_blocked_while_tasks_are_running(tmp_path, monkeypatch):
    request_path, _operation_path = _configure_update_paths(tmp_path, monkeypatch)
    status_path = _write_status(tmp_path, update_available=True)
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(status_path))
    monkeypatch.setattr(
        update,
        "collect_update_readiness",
        lambda: {
            "busy": True,
            "reasons": ["automation_jobs", "browser_busy"],
            "counts": {},
        },
    )

    app = FastAPI()
    app.include_router(update.router, prefix="/api/v1")
    token = create_access_token({"sub": "tester"})
    response = TestClient(app).post(
        "/api/v1/update/apply",
        headers={"Authorization": f"Bearer {token}"},
    )

    assert response.status_code == 409
    assert "自动化任务" in response.json()["detail"]
    assert "占用中的浏览器" in response.json()["detail"]
    assert not request_path.exists()
