"""账号地区（纯 HTTP 实测 + 手动标记 + 筛选 + 批量接口 + 迁移回填）单元测试。"""
from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from alembic.config import Config
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from alembic import command
from deps import verify_token
from models.database import get_db
from models.orm import Account, Base
from routers.accounts import router as accounts_router
from services import payments_api
from services import region as region_service
from services.payments_api import (
    PaymentsRegionProbeResult,
    build_google_domain_cookie_jar,
    fetch_payments_region_by_cookies,
    format_payments_profile_id,
    parse_payments_home_html,
)

SAMPLE_REAUTH_US_HTML = """
<html><body>
<script class="ds:1">AF_initDataCallback({key: 'ds:1', hash: '1', data:[2,[["Shantel Doan","923734125961","TOKEN",null,"United States"]],null,"923734125961"], sideChannel: {}});</script>
<script class="ds:0">AF_initDataCallback({key: 'ds:0', hash: '2', data:["923734125961",[17,14],["https://payments.google.com/legaldocument?family=0.buyertos&gl=US&hl=en",null,"https://payments.google.com/legaldocument?family=0.electroniccommunications&gl=ZZ"],"US",0,1,3], sideChannel: {}});</script>
</body></html>
"""

SAMPLE_MULTI_PROFILE_VN_HTML = """
<html><body>
<script class="ds:1">AF_initDataCallback({key: 'ds:1', hash: '1', data:[2,[["Old US","111122223333","T1",null,"United States"],["Active VN","444455556666","T2",null,"Vietnam"]],null,"444455556666"], sideChannel: {}});</script>
<script class="ds:0">AF_initDataCallback({key: 'ds:0', hash: '2', data:["444455556666",[17],["https://payments.google.com/legaldocument?family=0.buyertos&gl=VN&hl=en"],"VN",0,1,3], sideChannel: {}});</script>
</body></html>
"""

SAMPLE_NO_PROFILE_HTML = """
<html><body>
<script class="ds:1">AF_initDataCallback({key: 'ds:1', hash: '1', data:[2,[],null,null], sideChannel: {}});</script>
<div>Add a payment method</div>
</body></html>
"""


def test_format_payments_profile_id():
    assert format_payments_profile_id("923734125961") == "9237-3412-5961"
    assert format_payments_profile_id("9237-3412-5961") == "9237-3412-5961"
    assert format_payments_profile_id("") == ""


def test_build_google_domain_cookie_jar_strips_host_only_cookies():
    jar = build_google_domain_cookie_jar(
        {
            "SID": "sid-val",
            "__Secure-1PSID": "p1-val",
            "OSID": "host-only-osid",
            "__Secure-OSID": "host-only-sosid",
            "LSID": "accounts-lsid",
            "__Host-GAPS": "gaps",
            "ACCOUNT_CHOOSER": "chooser",
            "_ga": "analytics",
        }
    )
    names = {c.name for c in jar.jar}
    assert names == {"SID", "__Secure-1PSID"}
    assert all(c.domain == ".google.com" for c in jar.jar)


def test_parse_payments_home_html_reauth_us():
    res = parse_payments_home_html(
        SAMPLE_REAUTH_US_HTML,
        "https://payments.google.com/gp/w/home/reauthprompt?hl=en&rtrp=/home/settings",
    )
    assert res.status == "detected"
    assert res.country_code == "US"
    assert res.country_name == "United States"
    assert res.profile_id == "9237-3412-5961"
    assert res.reauth_required is True


def test_parse_payments_home_html_multi_profile_vn():
    res = parse_payments_home_html(
        SAMPLE_MULTI_PROFILE_VN_HTML,
        "https://payments.google.com/gp/w/home/settings?hl=en",
    )
    assert res.status == "detected"
    assert res.country_code == "VN"
    assert res.country_name == "Vietnam"
    assert res.profile_id == "4444-5555-6666"
    assert res.reauth_required is False


def test_parse_payments_home_html_no_profile_and_auth_expired():
    no_prof = parse_payments_home_html(
        SAMPLE_NO_PROFILE_HTML,
        "https://payments.google.com/gp/w/home/signup?hl=en",
    )
    assert no_prof.status == "no_profile"

    expired = parse_payments_home_html(
        "<html>signin</html>",
        "https://accounts.google.com/v3/signin/identifier?continue=https://payments.google.com",
    )
    assert expired.status == "auth_expired"

    mismatch = parse_payments_home_html(
        "<html>mismatch</html>",
        "https://accounts.google.com/CookieMismatch",
    )
    assert mismatch.status == "auth_expired"


def test_fetch_payments_region_by_cookies_requires_auth_cookies():
    res = fetch_payments_region_by_cookies({"_ga": "123", "OSID": "only-osid"})
    assert res.status == "auth_expired"


@pytest.fixture
def api_env(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)

    from contextlib import contextmanager

    @contextmanager
    def fake_get_db_session():
        db = Session()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(region_service, "get_db_session", fake_get_db_session)

    app = FastAPI()
    app.include_router(accounts_router, prefix="/api/v1")
    app.dependency_overrides[verify_token] = lambda: "test-token"

    def override_get_db():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    client = TestClient(app)
    yield client, Session
    engine.dispose()


def test_manual_mark_filter_and_preserve_verified_on_edit(api_env):
    client, Session = api_env

    # 创建时直接手动标记美区
    r1 = client.post(
        "/api/v1/accounts",
        json={"email": "native.manual@example.com", "password": "pw", "region_code": "US"},
    )
    assert r1.status_code == 201
    id_manual = r1.json()["id"]

    # 预置：实测 US、实测 VN、实测无付款资料、地区未知
    with Session() as db:
        a_ver_us = Account(
            email="ver.us@example.com",
            region_code="US",
            region_source="verified",
            region_profile_id="9237-3412-5961",
            region_verified_at=datetime.now(UTC),
        )
        a_vn = Account(
            email="ver.vn@example.com",
            region_code="VN",
            region_source="verified",
        )
        a_none = Account(
            email="no.prof@example.com",
            region_code="NONE",
            region_source="verified",
        )
        a_unk = Account(email="unknown@example.com")
        db.add_all([a_ver_us, a_vn, a_none, a_unk])
        db.commit()
        id_ver_us, id_unk = a_ver_us.id, a_unk.id

    # 仅改备注时，即使传入 region_code="US" 或省略，都不应把 verified 降级成 manual
    upd = client.put(
        f"/api/v1/accounts/{id_ver_us}",
        json={"email": "ver.us@example.com", "notes": "updated note", "region_code": "US"},
    )
    assert upd.status_code == 200
    got = client.get(f"/api/v1/accounts/{id_ver_us}").json()
    assert got["region_code"] == "US"
    assert got["region_source"] == "verified"
    assert got["region_profile_id"] == "9237-3412-5961"

    # 地区筛选测试
    assert client.get("/api/v1/accounts?region=us").json()["total"] == 2
    assert client.get("/api/v1/accounts?region=non_us").json()["total"] == 1
    assert client.get("/api/v1/accounts?region=no_profile").json()["total"] == 1
    assert client.get("/api/v1/accounts?region=need_change").json()["total"] == 2
    assert client.get("/api/v1/accounts?region=unknown").json()["total"] == 1

    # 批量手动标记与清除
    r_batch = client.post(
        "/api/v1/accounts/batch-region",
        json={"account_ids": [id_unk], "region_code": "US"},
    )
    assert r_batch.status_code == 200
    assert client.get(f"/api/v1/accounts/{id_unk}").json()["region_source"] == "manual"

    r_clear = client.post(
        "/api/v1/accounts/batch-region",
        json={"account_ids": [id_manual], "region_code": ""},
    )
    assert r_clear.status_code == 200
    cleared = client.get(f"/api/v1/accounts/{id_manual}").json()
    assert cleared["region_code"] == ""
    assert cleared["region_source"] == ""

    # 不允许 inferred 来源
    with Session() as db, pytest.raises(ValueError, match="不支持的地区来源"):
        region_service.save_account_region(
            db, id_unk, region_code="US", region_source="inferred"
        )


def test_batch_and_single_http_region_probe(api_env):
    client, Session = api_env
    with Session() as db:
        a_us = Account(
            email="probe.us@example.com",
            cookies_json=json.dumps({"SID": "s-us"}),
        )
        a_vn = Account(
            email="probe.vn@example.com",
            cookies_json=json.dumps({"SID": "s-vn"}),
        )
        a_none = Account(
            email="probe.none@example.com",
            cookies_json=json.dumps({"SID": "s-none"}),
        )
        a_expired_manual = Account(
            email="expired.manual@example.com",
            cookies_json=json.dumps({"SID": "s-exp"}),
            region_code="US",
            region_source="manual",
        )
        a_no_ck = Account(email="nock@example.com")
        db.add_all([a_us, a_vn, a_none, a_expired_manual, a_no_ck])
        db.commit()
        ids = [a_us.id, a_vn.id, a_none.id, a_expired_manual.id, a_no_ck.id]

    def fake_fetch(cookies, **_kwargs):
        sid = cookies.get("SID")
        if sid == "s-us":
            return PaymentsRegionProbeResult(
                status="detected",
                country_code="US",
                country_name="United States",
                profile_id="9237-3412-5961",
                reauth_required=True,
                message="已实测地区：United States (US)",
            )
        if sid == "s-vn":
            return PaymentsRegionProbeResult(
                status="detected",
                country_code="VN",
                country_name="Vietnam",
                profile_id="1234-5678-9012",
                message="已实测地区：Vietnam (VN)",
            )
        if sid == "s-none":
            return PaymentsRegionProbeResult(
                status="no_profile",
                message="账号当前无 Google Payments 付款资料",
            )
        return PaymentsRegionProbeResult(status="auth_expired", message="已失效")

    with patch.object(region_service, "fetch_payments_region_by_cookies", side_effect=fake_fetch):
        # only_unknown=True 仅测有 CK 且地区未知的 3 个账号
        r_auto = client.post("/api/v1/accounts/check-region", json={"only_unknown": True})
        assert r_auto.status_code == 200
        body = r_auto.json()
        assert body["total"] == 3
        assert body["us_count"] == 1
        assert body["other_count"] == 1
        assert body["no_profile_count"] == 1

        # 显式传入包含已过期 Cookies 的手动美区号和无 Cookies 号：
        # 1) 不覆盖手动美区号；2) 准确报告 auth_expired 与 no_cookies
        r_sel = client.post(
            "/api/v1/accounts/check-region",
            json={"account_ids": [ids[3], ids[4]], "only_unknown": False},
        )
        assert r_sel.status_code == 200
        sel_body = r_sel.json()
        assert sel_body["auth_expired_count"] == 1
        assert sel_body["no_cookies_count"] == 1

        still_manual = client.get(f"/api/v1/accounts/{ids[3]}").json()
        assert still_manual["region_code"] == "US"
        assert still_manual["region_source"] == "manual"

        # 单账号实测端点
        r_one = client.post(f"/api/v1/accounts/{ids[0]}/check-region")
        assert r_one.status_code == 200
        assert r_one.json()["region_code"] == "US"
        assert r_one.json()["region_profile_id"] == "9237-3412-5961"


def test_alembic_region_migration_backfills_verified_payment_profiles():
    """验证迁移 c4e8a91b3d20 能把既有 verified payment_profiles 自动回填到 accounts。"""
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(
            text(
                "CREATE TABLE accounts ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "email TEXT NOT NULL)"
            )
        )
        conn.execute(
            text(
                "CREATE TABLE payment_profiles ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT, "
                "account_id INTEGER NOT NULL, "
                "country VARCHAR(2) NOT NULL, "
                "payments_profile_id VARCHAR(64) NOT NULL, "
                "status VARCHAR(32) NOT NULL, "
                "verified_at TIMESTAMP NULL, "
                "updated_at TIMESTAMP NULL)"
            )
        )
        conn.execute(text("INSERT INTO accounts (id, email) VALUES (1, 'a@ex.com'), (2, 'b@ex.com')"))
        conn.execute(
            text(
                "INSERT INTO payment_profiles "
                "(account_id, country, payments_profile_id, status) "
                "VALUES (1, 'US', '8086-7476-0090', 'verified'), "
                "       (2, 'US', '', 'failed')"
            )
        )
        alembic_cfg = Config(str(Path(payments_api.__file__).resolve().parents[1] / "alembic.ini"))
        alembic_cfg.attributes["connection"] = conn
        command.stamp(alembic_cfg, "9d0f6a4b2c1e")
        command.upgrade(alembic_cfg, "c4e8a91b3d20")

        rows = conn.execute(
            text("SELECT id, region_code, region_source, region_profile_id FROM accounts ORDER BY id")
        ).fetchall()
        assert rows[0] == (1, "US", "verified", "8086-7476-0090")
        assert rows[1] == (2, "", "", "")
    engine.dispose()
