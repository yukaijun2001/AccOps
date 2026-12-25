"""账号手动状态（下拉框）接口测试。"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token, get_account_service
from models.orm import Account, Base
from routers import accounts as accounts_router
from services import account as account_service_mod
from services.account import AccountService


@pytest.fixture
def status_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_foreign_keys(dbapi_connection, _connection_record):
        cursor = dbapi_connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(bind=engine)
    session_local = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def fake_get_db_session():
        db = session_local()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(account_service_mod, "get_db_session", fake_get_db_session)

    app = FastAPI()
    app.include_router(accounts_router.router, prefix="/api/v1")

    def override_service():
        db = session_local()
        try:
            yield AccountService(db)
        finally:
            db.close()

    app.dependency_overrides[get_account_service] = override_service
    token = create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {token}"}

    yield app, session_local, headers

    engine.dispose()


def test_set_account_status_roundtrip(status_env):
    app, session_local, headers = status_env
    with session_local() as db:
        account_id = AccountService(db).create(email="status@example.com")

    with TestClient(app) as client:
        for expected in ("unusable", "retired", "abandoned", ""):
            response = client.put(
                f"/api/v1/accounts/{account_id}/status",
                json={"status": expected},
                headers=headers,
            )
            assert response.status_code == 200, response.text
            assert response.json() == {"message": "账号状态已更新", "status": expected}

            detail = client.get(f"/api/v1/accounts/{account_id}", headers=headers)
            assert detail.status_code == 200
            assert detail.json()["status"] == expected

    # 恢复正常后 retired_at 一并清空；手动标记已退组时补上 retired_at
    with session_local() as db:
        account = db.get(Account, account_id)
        assert account is not None
        assert account.retired_at is None

        assert AccountService(db).set_status(account_id, "retired") is True
        db.refresh(account)
        assert account.status == "retired"
        assert account.retired_at is not None


def test_set_account_status_rejects_unknown_value(status_env):
    app, session_local, headers = status_env
    with session_local() as db:
        account_id = AccountService(db).create(email="bad-status@example.com")

    with TestClient(app) as client:
        response = client.put(
            f"/api/v1/accounts/{account_id}/status",
            json={"status": "paused"},
            headers=headers,
        )
        assert response.status_code == 422

        detail = client.get(f"/api/v1/accounts/{account_id}", headers=headers)
        assert detail.json()["status"] == ""

    with session_local() as db, pytest.raises(ValueError):
        AccountService(db).set_status(account_id, "paused")


def test_set_account_status_missing_account_returns_404(status_env):
    app, _session_local, headers = status_env
    with TestClient(app) as client:
        response = client.put(
            "/api/v1/accounts/999999/status",
            json={"status": "unusable"},
            headers=headers,
        )
        assert response.status_code == 404


def test_legacy_status_endpoints_still_work(status_env):
    app, session_local, headers = status_env
    with session_local() as db:
        account_id = AccountService(db).create(email="legacy@example.com")

    with TestClient(app) as client:
        assert client.post(
            f"/api/v1/accounts/{account_id}/mark-unusable", headers=headers
        ).status_code == 200
        detail = client.get(f"/api/v1/accounts/{account_id}", headers=headers)
        assert detail.json()["status"] == "unusable"

        assert client.post(
            f"/api/v1/accounts/{account_id}/clear-status", headers=headers
        ).status_code == 200
        detail = client.get(f"/api/v1/accounts/{account_id}", headers=headers)
        assert detail.json()["status"] == ""
