"""更新状态接口、状态文件容错和安全更新空闲检查测试。"""

from __future__ import annotations

import json

from fastapi import FastAPI
from fastapi.testclient import TestClient

from deps import create_access_token
from routers import update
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
