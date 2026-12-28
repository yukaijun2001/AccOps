"""新手引导进度统计、环境自检与状态持久化测试"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import config
from deps import create_access_token
from models import database as db_mod
from models.database import get_db
from models.orm import Account, Base, Group
from routers import onboarding as onboarding_router
from services import onboarding as onboarding_svc
from services import runtime_config


@pytest.fixture
def onboarding_client(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionFactory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextmanager
    def fake_get_db_session():
        session = SessionFactory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    def override_get_db():
        session = SessionFactory()
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(db_mod, "get_db_session", fake_get_db_session)
    runtime_config.invalidate()

    app = FastAPI()
    app.include_router(onboarding_router.router, prefix="/api/v1")
    app.dependency_overrides[get_db] = override_get_db

    token = create_access_token({"sub": "admin"})
    client = TestClient(app, headers={"Authorization": f"Bearer {token}"})
    yield client, SessionFactory
    runtime_config.invalidate()


def test_empty_db_shows_onboarding_banner_with_zero_progress(onboarding_client):
    client, _ = onboarding_client
    resp = client.get("/api/v1/onboarding")
    assert resp.status_code == 200
    data = resp.json()
    assert data["dismissed"] is False
    assert data["should_show_banner"] is True
    assert data["completed_count"] == 0
    assert data["total_steps"] == 5
    assert all(not step["done"] for step in data["steps"])


def test_steps_auto_complete_from_real_database_state(onboarding_client):
    client, SessionFactory = onboarding_client

    with SessionFactory() as db:
        group = Group(name="美区组1", member_count=1)
        db.add(group)
        db.flush()
        acc = Account(
            email="starter@example.com",
            cookies_json='[{"name":"SID","value":"abc"}]',
            region_code="US",
            region_source="verified",
            family_group_id=group.id,
        )
        db.add(acc)
        db.flush()
        group.main_account_id = acc.id
        db.commit()

    resp = client.get("/api/v1/onboarding")
    assert resp.status_code == 200
    data = resp.json()
    steps = {s["key"]: s["done"] for s in data["steps"]}
    assert steps["env_check"] is False
    assert steps["import_accounts"] is True
    assert steps["login_cookies"] is True
    assert steps["check_region"] is True
    assert steps["create_group"] is True
    assert data["completed_count"] == 4
    assert data["should_show_banner"] is True


def test_self_check_success_marks_env_step_done(onboarding_client, monkeypatch):
    client, SessionFactory = onboarding_client

    monkeypatch.setattr(onboarding_svc, "find_chromium_binary", lambda: "/usr/bin/chromium")

    async def fake_probe(key: str, label: str, url: str, *, timeout: float = 6.0):
        return {
            "key": key,
            "label": label,
            "status": "ok",
            "latency_ms": 42,
            "message": "连通正常（HTTP 204，42ms）",
            "suggestion": "",
        }

    monkeypatch.setattr(onboarding_svc, "_probe_http_endpoint", fake_probe)

    # 同时把其余 4 步补齐，验证全部 5 步完成后 banner 自动收起
    with SessionFactory() as db:
        group = Group(name="美区组1", member_count=1)
        db.add(group)
        db.flush()
        acc = Account(
            email="starter@example.com",
            cookies_json='[{"name":"SID","value":"abc"}]',
            region_code="US",
            region_source="verified",
            family_group_id=group.id,
        )
        db.add(acc)
        db.flush()
        group.main_account_id = acc.id
        db.commit()

    resp = client.post("/api/v1/onboarding/self-check")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is True
    assert len(payload["checks"]) == 5
    assert payload["onboarding"]["completed_count"] == 5
    assert payload["onboarding"]["all_completed"] is True
    assert payload["onboarding"]["should_show_banner"] is False
    assert payload["onboarding"]["env_verified_at"] is not None


def test_self_check_failure_does_not_mark_env_done(onboarding_client, monkeypatch):
    client, _ = onboarding_client
    monkeypatch.setattr(onboarding_svc, "find_chromium_binary", lambda: "/usr/bin/chromium")

    async def fake_probe_fail(key: str, label: str, url: str, *, timeout: float = 6.0):
        return {
            "key": key,
            "label": label,
            "status": "error",
            "latency_ms": 5000,
            "message": "无法连接（ConnectTimeout，耗时 5000ms）",
            "suggestion": "请检查宿主机代理",
        }

    monkeypatch.setattr(onboarding_svc, "_probe_http_endpoint", fake_probe_fail)

    resp = client.post("/api/v1/onboarding/self-check")
    assert resp.status_code == 200
    payload = resp.json()
    assert payload["ok"] is False
    steps = {s["key"]: s["done"] for s in payload["onboarding"]["steps"]}
    assert steps["env_check"] is False


def test_desktop_self_check_uses_app_specific_recovery_guidance(onboarding_client, monkeypatch):
    client, _ = onboarding_client
    monkeypatch.setattr(config, "DESKTOP", True)

    def fail_database_probe(_query):
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(onboarding_svc, "text", fail_database_probe)
    monkeypatch.setattr(onboarding_svc, "find_chromium_binary", lambda: "/bundle/Google Chrome for Testing")

    async def fake_probe(key: str, label: str, url: str, *, timeout: float = 6.0):
        return {
            "key": key,
            "label": label,
            "status": "ok",
            "latency_ms": 12,
            "message": "连通正常",
            "suggestion": "",
        }

    monkeypatch.setattr(onboarding_svc, "_probe_http_endpoint", fake_probe)
    response = client.post("/api/v1/onboarding/self-check")
    assert response.status_code == 200
    checks = {item["key"]: item for item in response.json()["checks"]}
    suggestion = checks["database"]["suggestion"]
    assert "重启 AccOps" in suggestion
    assert "应用内环境状态" in suggestion and "桌面应用日志" in suggestion
    assert "docker" not in suggestion.lower() and "start.sh" not in suggestion


def test_desktop_missing_browser_prompts_reinstall_or_logs(onboarding_client, monkeypatch):
    client, _ = onboarding_client
    monkeypatch.setattr(config, "DESKTOP", True)
    monkeypatch.setattr(onboarding_svc, "find_chromium_binary", lambda: None)

    async def fake_probe(key: str, label: str, url: str, *, timeout: float = 6.0):
        return {
            "key": key,
            "label": label,
            "status": "ok",
            "latency_ms": 12,
            "message": "连通正常",
            "suggestion": "",
        }

    monkeypatch.setattr(onboarding_svc, "_probe_http_endpoint", fake_probe)
    response = client.post("/api/v1/onboarding/self-check")
    checks = {item["key"]: item for item in response.json()["checks"]}
    suggestion = checks["browser"]["suggestion"]
    assert "重启 AccOps" in suggestion
    assert "桌面应用日志" in suggestion
    assert "docker" not in suggestion.lower() and "start.sh" not in suggestion


def test_dismiss_and_restore_onboarding_banner(onboarding_client):
    client, _ = onboarding_client

    resp = client.put("/api/v1/onboarding/state", json={"dismissed": True})
    assert resp.status_code == 200
    assert resp.json()["dismissed"] is True
    assert resp.json()["should_show_banner"] is False

    resp2 = client.put("/api/v1/onboarding/state", json={"dismissed": False})
    assert resp2.status_code == 200
    assert resp2.json()["dismissed"] is False
    assert resp2.json()["should_show_banner"] is True
