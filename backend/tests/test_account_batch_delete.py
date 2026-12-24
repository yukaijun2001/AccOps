"""批量删除账号接口测试。"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token, get_account_service
from models.orm import Account, Base, Tag, account_tags_table
from routers import accounts as accounts_router
from services import account as account_service_mod
from services.account import AccountService


@pytest.fixture
def batch_delete_env(monkeypatch):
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


def test_batch_delete_validates_payload(batch_delete_env):
    app, _session_local, headers = batch_delete_env
    with TestClient(app) as client:
        empty = client.post(
            "/api/v1/accounts/batch-delete",
            json={"account_ids": []},
            headers=headers,
        )
        assert empty.status_code == 400
        assert "不能为空" in empty.json()["detail"]

        invalid = client.post(
            "/api/v1/accounts/batch-delete",
            json={"account_ids": [1, 0]},
            headers=headers,
        )
        assert invalid.status_code == 400
        assert "正整数" in invalid.json()["detail"]


def test_batch_delete_removes_selected_accounts_and_reports_missing(batch_delete_env):
    app, session_local, headers = batch_delete_env
    with session_local() as db:
        service = AccountService(db)
        first_id = service.create(email="first@example.com")
        second_id = service.create(email="second@example.com")
        keep_id = service.create(email="keep@example.com")
        tag = Tag(name="to-remove")
        db.add(tag)
        db.commit()
        db.refresh(tag)
        service.batch_update_tags([first_id], [tag.id])

    with TestClient(app) as client:
        response = client.post(
            "/api/v1/accounts/batch-delete",
            json={"account_ids": [first_id, second_id, second_id, 999999]},
            headers=headers,
        )

        assert response.status_code == 200
        payload = response.json()
        assert payload == {
            "message": "已删除 2 个账号，另有 1 个账号不存在或已被删除",
            "deleted_count": 2,
            "deleted_ids": [first_id, second_id],
            "missing_count": 1,
            "missing_ids": [999999],
        }

        assert client.get(f"/api/v1/accounts/{first_id}", headers=headers).status_code == 404
        assert client.get(f"/api/v1/accounts/{second_id}", headers=headers).status_code == 404
        remaining = client.get(f"/api/v1/accounts/{keep_id}", headers=headers)
        assert remaining.status_code == 200
        assert remaining.json()["email"] == "keep@example.com"

    with session_local() as db:
        assert db.query(Account).count() == 1
        assert (
            db.query(account_tags_table)
            .filter(account_tags_table.c.account_id == first_id)
            .count()
            == 0
        )


def test_batch_delete_all_missing_is_idempotent(batch_delete_env):
    app, _session_local, headers = batch_delete_env
    with TestClient(app) as client:
        response = client.post(
            "/api/v1/accounts/batch-delete",
            json={"account_ids": [123456]},
            headers=headers,
        )

    assert response.status_code == 200
    assert response.json()["deleted_count"] == 0
    assert response.json()["missing_ids"] == [123456]
    assert response.json()["message"] == "所选账号不存在或已被删除"
