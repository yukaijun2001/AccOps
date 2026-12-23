"""全量/按条件/按勾选导出账号 (.txt / json) 测试。"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token, get_account_service
from models.orm import Base, Tag
from routers import accounts as accounts_router
from services import account as account_service_mod
from services.account import AccountService, update_account_fields


@pytest.fixture
def export_env(monkeypatch):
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

    app = FastAPI()
    app.include_router(accounts_router.router, prefix="/api/v1")

    def override_service():
        db = SessionLocal()
        try:
            yield AccountService(db)
        finally:
            db.close()

    app.dependency_overrides[get_account_service] = override_service

    token = create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {token}"}

    yield app, SessionLocal, headers

    engine.dispose()


def test_export_all_accounts_txt_and_reflects_modified_passwords(export_env):
    """导出所有邮箱为 txt（一行一个：email----password----totp），改密后导出自动为新密码。"""
    app, SessionLocal, headers = export_env

    with SessionLocal() as db:
        svc = AccountService(db)
        id1 = svc.create(email="alice@gmail.com", password="OldPassword1", totp_secret="TOTPAAAA1111")
        id2 = svc.create(email="bob@gmail.com", password="OldPassword2", totp_secret="TOTPBBBB2222")
        id3 = svc.create(email="carol@gmail.com", password="OldPassword3", totp_secret="")

    # 1. 通过自动化改密落库路径 (update_account_fields) 修改 alice 的密码
    update_account_fields(id1, password="NewAutoPassword99")
    # 2. 通过编辑账号接口路径 (AccountService.update) 修改 bob 的密码
    with SessionLocal() as db:
        svc = AccountService(db)
        svc.update(
            account_id=id2,
            email="bob@gmail.com",
            password="NewEditedPassword88",
            totp_secret="TOTPBBBB2222",
        )

    with TestClient(app) as client:
        resp = client.get("/api/v1/accounts/export", headers=headers)
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/plain")
        assert resp.headers["x-export-count"] == "3"
        assert "accounts-all-3-" in resp.headers["content-disposition"]
        assert resp.headers["cache-control"] == "no-store"

        lines = resp.text.splitlines()
        assert len(lines) == 3
        assert set(lines) == {
            "alice@gmail.com----NewAutoPassword99----TOTPAAAA1111",
            "bob@gmail.com----NewEditedPassword88----TOTPBBBB2222",
            "carol@gmail.com----OldPassword3----",
        }
        assert "OldPassword1" not in resp.text
        assert "OldPassword2" not in resp.text

        # 同步验证 json 格式与勾选子集保序导出
        subset = client.get(
            f"/api/v1/accounts/export?format=json&account_ids={id3},{id1}",
            headers=headers,
        )
        assert subset.status_code == 200
        payload = subset.json()
        assert payload["total"] == 2
        assert [a["id"] for a in payload["accounts"]] == [id3, id1]
        assert payload["accounts"][1]["password"] == "NewAutoPassword99"


def test_export_all_accounts_is_not_paginated_and_supports_tag_filter(export_env):
    """超过默认每页 20 条时导出全部不截断，且带标签筛选 + 排序可正常导出。"""
    app, SessionLocal, headers = export_env

    with SessionLocal() as db:
        tag = Tag(name="VIP")
        db.add(tag)
        db.commit()
        db.refresh(tag)
        tag_id = tag.id

        svc = AccountService(db)
        for i in range(25):
            svc.create(
                email=f"user{i:02d}@gmail.com",
                password=f"PassWord{i:02d}",
                totp_secret=f"SECRET{i:02d}",
                tag_ids=[tag_id] if i < 5 else None,
                region_code="US" if i < 10 else "JP",
            )

    with TestClient(app) as client:
        resp_all = client.get("/api/v1/accounts/export", headers=headers)
        assert resp_all.status_code == 200
        assert resp_all.headers["x-export-count"] == "25"
        assert len(resp_all.text.splitlines()) == 25

        resp_tagged = client.get(
            f"/api/v1/accounts/export?tag_ids={tag_id}&region=us&sort_by=updated_at&sort_order=desc",
            headers=headers,
        )
        assert resp_tagged.status_code == 200
        assert resp_tagged.headers["x-export-count"] == "5"
        assert len(resp_tagged.text.splitlines()) == 5


def test_export_empty_database(export_env):
    """无账号时正常返回 200 且空文本。"""
    app, _SessionLocal, headers = export_env

    with TestClient(app) as client:
        resp = client.get("/api/v1/accounts/export", headers=headers)
        assert resp.status_code == 200
        assert resp.headers["x-export-count"] == "0"
        assert resp.text == ""
