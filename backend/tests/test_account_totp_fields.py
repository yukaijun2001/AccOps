"""账号「新2fa」字段与 2FA 密钥格式规范化测试。"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models.orm import Account, Base
from services.account import AccountService, format_account_export_line

LOWER_SPACED_KEY = "p7q7 vak4 q2vb 2gk7 aaaa bbbb cccc dddd"
NORMALIZED_KEY = "P7Q7VAK4Q2VB2GK7AAAABBBBCCCCDDDD"


@pytest.fixture
def db_session():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


def test_new_totp_secret_absent_before_rebind(db_session):
    svc = AccountService(db_session)
    account_id = svc.create(
        email="before@gmail.com",
        password="pw",
        totp_secret=LOWER_SPACED_KEY,
    )
    db_session.expire_all()

    data = svc.get_by_id(account_id)
    assert data is not None
    # 写入时就统一为大写、无空格的 2FA 格式
    assert data["totp_secret"] == NORMALIZED_KEY
    assert data["new_totp_secret"] == ""
    assert data["totp_secret_changed_at"] is None


def test_new_totp_secret_populated_after_rebind_and_normalized(db_session):
    svc = AccountService(db_session)
    account_id = svc.create(email="after@gmail.com", password="pw", totp_secret="AAAA")
    changed_at = datetime(2026, 12, 24, 13, 0, tzinfo=UTC)

    # 模拟换绑成功落库：旧数据 / Google setup key 可能是小写带空格
    row = db_session.get(Account, account_id)
    row.totp_secret = LOWER_SPACED_KEY
    row.totp_secret_changed_at = changed_at
    db_session.commit()
    db_session.expire_all()

    data = svc.get_by_id(account_id)
    assert data["totp_secret"] == NORMALIZED_KEY
    assert data["new_totp_secret"] == NORMALIZED_KEY
    assert data["new_totp_secret"] == data["new_totp_secret"].upper()
    assert " " not in data["new_totp_secret"]
    # SQLite 会丢失 timezone 信息，这里只比较本地时间部分
    assert data["totp_secret_changed_at"].startswith("2026-12-24T13:00:00")


def test_update_normalizes_totp_and_clears_changed_at_when_empty(db_session):
    svc = AccountService(db_session)
    account_id = svc.create(email="clear@gmail.com", password="pw", totp_secret=NORMALIZED_KEY)
    row = db_session.get(Account, account_id)
    row.totp_secret_changed_at = datetime(2026, 12, 24, 13, 0, tzinfo=UTC)
    db_session.commit()

    svc.update(
        account_id=account_id,
        email="clear@gmail.com",
        password="pw",
        totp_secret=LOWER_SPACED_KEY,
    )
    db_session.expire_all()
    data = svc.get_by_id(account_id)
    assert data["totp_secret"] == NORMALIZED_KEY
    assert data["new_totp_secret"] == NORMALIZED_KEY

    svc.update(account_id=account_id, email="clear@gmail.com", password="pw", totp_secret="")
    db_session.expire_all()
    data = svc.get_by_id(account_id)
    assert data["totp_secret"] == ""
    assert data["new_totp_secret"] == ""
    assert data["totp_secret_changed_at"] is None


def test_bulk_import_and_export_normalize_totp_format(db_session):
    svc = AccountService(db_session)
    result = svc.bulk_import(
        [
            {
                "email": "import@gmail.com",
                "password": "pw",
                "recovery_email": "",
                "totp_secret": LOWER_SPACED_KEY,
                "notes": "",
            }
        ]
    )
    assert result["success"] == 1
    row = db_session.query(Account).filter(Account.email == "import@gmail.com").first()
    assert row is not None
    assert row.totp_secret == NORMALIZED_KEY

    exported = svc.list_for_export()
    assert len(exported) == 1
    assert exported[0]["totp_secret"] == NORMALIZED_KEY

    line = format_account_export_line("import@gmail.com", "pw", LOWER_SPACED_KEY)
    assert line.endswith(f"----{NORMALIZED_KEY}")
