"""仪表盘统计路由测试。"""

from __future__ import annotations

import time
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token
from models.database import get_db
from models.orm import Account, Base, BrowserProfile, Group, PaymentProfile, SmsProvider
from routers import dashboard


@pytest.fixture
def dashboard_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    try:
        yield SimpleNamespace(engine=engine, session_factory=session_factory)
    finally:
        engine.dispose()


@pytest.fixture
def client(dashboard_env, monkeypatch):
    monkeypatch.setattr(dashboard.browser_manager, "get_running_ids", lambda: [])
    monkeypatch.setattr(dashboard.automation_job_manager, "list_jobs", lambda: [])

    app = FastAPI()
    app.include_router(dashboard.router, prefix="/api/v1")

    def override_db():
        with dashboard_env.session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    token = create_access_token({"sub": "tester"})
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as test_client:
        yield test_client


def _make_payment_profile(
    account_id: int,
    *,
    country: str = "US",
    status: str = "verified",
    error_code: str = "",
) -> PaymentProfile:
    return PaymentProfile(
        account_id=account_id,
        country=country,
        cardholder_name="Cardholder",
        address_line1="525 Washington Boulevard",
        address_line2="",
        city="Jersey City",
        state="NJ",
        postal_code="07310",
        card_number="4242424242424242",
        card_cvc="123",
        card_last4="4242",
        expiry_month=12,
        expiry_year=2029,
        status=status,
        provider_error_code=error_code,
    )


def test_dashboard_requires_authentication(dashboard_env):
    app = FastAPI()
    app.include_router(dashboard.router, prefix="/api/v1")

    def override_db():
        with dashboard_env.session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as unauthenticated:
        resp = unauthenticated.get("/api/v1/dashboard")

    assert resp.status_code in (401, 403)


def test_dashboard_empty_database(client):
    resp = client.get("/api/v1/dashboard")
    assert resp.status_code == 200
    data = resp.json()

    assert data["total_accounts"] == 0
    assert data["total_groups"] == 0
    assert data["with_2fa"] == 0
    assert data["without_2fa"] == 0
    assert data["with_group"] == 0
    assert data["recent_accounts"] == []
    assert data["accounts_summary"]["total"] == 0
    assert data["payments_summary"] == {
        "verified_us": 0,
        "verified_us_manual": 0,
        "verified_other": 0,
        "failed": 0,
        "configured": 0,
        "no_profile": 0,
        "unknown": 0,
        "unconfigured": 0,
    }
    assert data["groups_summary"] == {
        "total_groups": 0,
        "total_seats_used": 0,
        "total_seats_capacity": 0,
        "available_seats": 0,
        "full_groups": 0,
        "pending_invites": 0,
        "items": [],
    }
    assert data["runtime_summary"] == {
        "running_browsers": 0,
        "running_browser_accounts": [],
        "running_jobs": 0,
        "recent_jobs": [],
    }
    assert data["alerts"] == []
    assert data["sms_summary"] == {"provider_count": 0, "providers": []}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("2027年1月13日", date(2027, 1, 13)),
        ("2026年03月05日 到期", date(2026, 3, 5)),
        ("2026-04-18", date(2026, 4, 18)),
        ("2026/05/09", date(2026, 5, 9)),
        ("Mar 23, 2026", date(2026, 3, 23)),
        ("January 2, 2027", date(2027, 1, 2)),
        ("23 Mar 2026", date(2026, 3, 23)),
        ("", None),
        (None, None),
        ("invalid date", None),
        ("2026-02-31", None),
    ],
)
def test_parse_subscription_expiry_formats(raw, expected):
    assert dashboard._parse_subscription_expiry(raw) == expected


def test_dashboard_aggregates_accounts_groups_payments_alerts_and_recent(dashboard_env, client):
    today = datetime.now(UTC).date()
    expired_str = (today - timedelta(days=3)).strftime("%Y年%m月%d日")
    soon_str = (today + timedelta(days=5)).strftime("%b %d, %Y")
    far_str = (today + timedelta(days=45)).isoformat()
    base_time = datetime(2026, 12, 20, 10, 0, 0, tzinfo=UTC)

    with dashboard_env.session_factory() as session:
        g_pending = Group(name="家庭组A", member_count=2, updated_at=base_time + timedelta(hours=1))
        g_full = Group(name="满员家庭组", member_count=6, updated_at=base_time + timedelta(hours=2))
        g_open = Group(name="空闲家庭组", member_count=1, updated_at=base_time + timedelta(hours=3))
        session.add_all([g_pending, g_full, g_open])
        session.flush()

        a_owner_us = Account(
            email="owner.a@example.com",
            totp_secret="SECRET1",
            cookies_json='[{"name":"SID"}]',
            family_group_id=g_pending.id,
            subscription_status="ultra",
            subscription_expiry=far_str,
            status="",
            updated_at=base_time + timedelta(minutes=60),
        )
        a_pending_fail = Account(
            email="pending.fail@example.com",
            totp_secret="SECRET2",
            cookies_json="",
            family_group_id=g_pending.id,
            is_family_pending=True,
            subscription_status="ultra",
            subscription_expiry=expired_str,
            status="",
            updated_at=base_time + timedelta(minutes=50),
        )
        a_unusable = Account(
            email="broken@example.com",
            totp_secret="",
            cookies_json="",
            family_group_id=None,
            subscription_status="free",
            subscription_expiry=expired_str,
            status="unusable",
            updated_at=base_time + timedelta(minutes=40),
        )
        a_retired = Account(
            email="retired@example.com",
            totp_secret="SECRET4",
            cookies_json='[{"name":"SID"}]',
            family_group_id=None,
            subscription_status="",
            subscription_expiry="",
            status="retired",
            updated_at=base_time + timedelta(minutes=30),
        )
        a_soon_configured = Account(
            email="soon.cfg@example.com",
            totp_secret="",
            cookies_json='[{"name":"SID"}]',
            family_group_id=g_open.id,
            subscription_status="ultra",
            subscription_expiry=soon_str,
            status="",
            updated_at=base_time + timedelta(minutes=20),
        )
        a_non_us = Account(
            email="jp.only@example.com",
            totp_secret="SECRET6",
            cookies_json='[{"name":"SID"}]',
            family_group_id=g_full.id,
            subscription_status="free",
            subscription_expiry="",
            status="",
            updated_at=base_time + timedelta(minutes=10),
        )
        session.add_all([a_owner_us, a_pending_fail, a_unusable, a_retired, a_soon_configured, a_non_us])
        session.flush()

        g_pending.main_account_id = a_owner_us.id
        g_full.main_account_id = a_non_us.id
        g_open.main_account_id = a_soon_configured.id

        session.add_all(
            [
                _make_payment_profile(a_owner_us.id, country="US", status="verified"),
                _make_payment_profile(
                    a_pending_fail.id,
                    country="US",
                    status="failed",
                    error_code="OR_PMCR_34",
                ),
                _make_payment_profile(a_soon_configured.id, country="US", status="configured"),
                _make_payment_profile(a_non_us.id, country="JP", status="verified"),
                SmsProvider(name="HeroSMS", provider_type="herosms", balance="12.50"),
            ]
        )
        session.commit()

    resp = client.get("/api/v1/dashboard")
    assert resp.status_code == 200
    data = resp.json()

    # 向后兼容顶层字段
    assert data["total_accounts"] == 6
    assert data["total_groups"] == 3
    assert data["with_2fa"] == 4
    assert data["without_2fa"] == 2
    assert data["with_group"] == 4

    # accounts_summary
    acc = data["accounts_summary"]
    assert acc["total"] == 6
    assert acc["active"] == 4
    assert acc["retired"] == 1
    assert acc["unusable"] == 1
    assert acc["with_cookies"] == 4
    assert acc["without_cookies"] == 2
    assert acc["with_2fa"] == 4
    assert acc["without_2fa"] == 2
    assert acc["with_group"] == 4
    assert acc["ungrouped"] == 0
    assert acc["pending_invites"] == 1
    assert acc["subscriptions"] == {"ultra": 3, "free": 2, "unknown": 1}

    # payments_summary
    assert data["payments_summary"] == {
        "verified_us": 1,
        "verified_us_manual": 0,
        "verified_other": 1,
        "failed": 1,
        "configured": 1,
        "no_profile": 0,
        "unknown": 2,
        "unconfigured": 2,
    }

    # groups_summary:
    # g_pending: effective_members=max(2,1)=2, pending=1 => occupied=3, available=3
    # g_full: effective_members=6, pending=0 => occupied=6, available=0 (full)
    # g_open: effective_members=max(1,1)=1, pending=0 => occupied=1, available=5
    gs = data["groups_summary"]
    assert gs["total_groups"] == 3
    assert gs["total_seats_capacity"] == 18
    assert gs["total_seats_used"] == 10
    assert gs["available_seats"] == 8
    assert gs["full_groups"] == 1
    assert gs["pending_invites"] == 1
    # 排序：有待接受邀请的组最优先，其次有空位按 updated_at 降序，满员组靠后
    assert [item["name"] for item in gs["items"]] == ["家庭组A", "空闲家庭组", "满员家庭组"]
    assert gs["items"][0]["member_count"] == 2
    assert gs["items"][0]["pending_count"] == 1
    assert gs["items"][0]["available_seats"] == 3
    assert gs["items"][0]["main_account_email"] == "owner.a@example.com"
    assert gs["items"][0]["subscription_status"] == "ultra"

    # alerts 优先级顺序
    alert_keys = [a["key"] for a in data["alerts"]]
    assert alert_keys == [
        "payments_failed",
        "unusable_accounts",
        "subscription_expiring",
        "pending_invites",
        "missing_cookies",
        "region_need_change",
        "missing_2fa",
    ]
    alerts_by_key = {a["key"]: a for a in data["alerts"]}
    assert alerts_by_key["payments_failed"]["severity"] == "error"
    assert alerts_by_key["payments_failed"]["samples"][0]["detail"] == "OR_PMCR_34"
    assert alerts_by_key["unusable_accounts"]["count"] == 1
    # subscription_expiring 仅针对 active 账号（expired_str 与 soon_str，排除 unusable 和 far_str）
    assert alerts_by_key["subscription_expiring"]["count"] == 2
    assert alerts_by_key["subscription_expiring"]["samples"][0]["email"] == "pending.fail@example.com"
    assert "已过期 3 天" in alerts_by_key["subscription_expiring"]["samples"][0]["detail"]
    assert alerts_by_key["subscription_expiring"]["samples"][1]["email"] == "soon.cfg@example.com"
    assert "5 天后到期" in alerts_by_key["subscription_expiring"]["samples"][1]["detail"]
    # pending_invites 只有一个组时直接指向该组详情页
    assert alerts_by_key["pending_invites"]["route"].startswith("/groups/")
    # region_need_change 包含 active 中非 US 且非 failed 的已识别/待切换账号：soon.cfg (configured) + jp.only (JP verified)
    assert alerts_by_key["region_need_change"]["count"] == 2
    assert alerts_by_key["region_need_change"]["severity"] == "warning"
    # missing_2fa 仅计算 active 账号（soon.cfg，不含 unusable）
    assert alerts_by_key["missing_2fa"]["count"] == 1

    # recent_accounts 按 updated_at 降序，并附带带时区的 ISO 时间和扩展字段
    recent = data["recent_accounts"]
    assert len(recent) == 6
    assert recent[0]["email"] == "owner.a@example.com"
    assert recent[-1]["email"] == "jp.only@example.com"
    assert recent[0]["group_name"] == "家庭组A"
    assert recent[0]["region_code"] == "US"
    assert recent[0]["region_source"] == "verified"
    assert recent[0]["payment_country"] == "US"
    assert recent[0]["payment_status"] == "verified"
    assert recent[0]["has_cookies"] is True
    assert recent[0]["has_2fa"] is True
    parsed_ts = datetime.fromisoformat(recent[0]["updated_at"])
    assert parsed_ts.tzinfo is not None

    # sms_summary
    assert data["sms_summary"] == {
        "provider_count": 1,
        "providers": [
            {
                "id": 1,
                "name": "HeroSMS",
                "provider_type": "herosms",
                "balance": "12.50",
            }
        ],
    }


def test_dashboard_counts_native_and_manual_us_without_payment_profile(client, dashboard_env):
    """原生美区实测与手动标记美区（无 payment_profiles 记录）应计入美区已就绪且不触发待改区告警。"""
    with dashboard_env.session_factory() as session:
        session.add_all(
            [
                Account(
                    email="native.us@example.com",
                    cookies_json='{"SID":"1"}',
                    totp_secret="JBSWY3DPEHPK3PXP",
                    region_code="US",
                    region_source="verified",
                    region_profile_id="9237-3412-5961",
                ),
                Account(
                    email="manual.us@example.com",
                    cookies_json='{"SID":"2"}',
                    totp_secret="JBSWY3DPEHPK3PXP",
                    region_code="US",
                    region_source="manual",
                ),
                Account(
                    email="unknown.one@example.com",
                    cookies_json='{"SID":"3"}',
                    totp_secret="JBSWY3DPEHPK3PXP",
                ),
                Account(
                    email="noprof.one@example.com",
                    cookies_json='{"SID":"4"}',
                    totp_secret="JBSWY3DPEHPK3PXP",
                    region_code="NONE",
                    region_source="verified",
                ),
            ]
        )
        session.commit()

    resp = client.get("/api/v1/dashboard")
    assert resp.status_code == 200
    data = resp.json()
    assert data["payments_summary"] == {
        "verified_us": 2,
        "verified_us_manual": 1,
        "verified_other": 0,
        "failed": 0,
        "configured": 0,
        "no_profile": 1,
        "unknown": 1,
        "unconfigured": 2,
    }
    alerts_by_key = {a["key"]: a for a in data["alerts"]}
    assert set(alerts_by_key.keys()) == {"region_need_change", "region_unknown"}
    assert alerts_by_key["region_need_change"]["count"] == 1
    assert alerts_by_key["region_need_change"]["samples"][0]["detail"] == "无付款资料"
    assert alerts_by_key["region_unknown"]["count"] == 1
    assert alerts_by_key["region_unknown"]["samples"][0]["detail"] == "有 CK 可检测"


def test_dashboard_runtime_summary_with_running_browsers_and_jobs(dashboard_env, monkeypatch):
    with dashboard_env.session_factory() as session:
        acct = Account(email="runner@example.com")
        session.add(acct)
        session.flush()
        p_bound = BrowserProfile(name="Profile A", account_id=acct.id)
        p_orphan = BrowserProfile(name="Standalone Profile", account_id=None)
        session.add_all([p_bound, p_orphan])
        session.commit()
        acct_id = acct.id
        p_bound_id = p_bound.id
        p_orphan_id = p_orphan.id

    now = time.time()
    fake_jobs = [
        {
            "job_id": "job-older",
            "account_id": acct_id,
            "action": "payments-country",
            "op_key": "payments-country",
            "status": "completed",
            "started_at": now - 120,
            "finished_at": now - 95,
            "steps": [{"name": "验证地区", "message": "已切换为 US"}],
            "result": {"success": True, "message": "已验证美国地区"},
        },
        {
            "job_id": "job-newer",
            "account_id": acct_id,
            "action": "login",
            "op_key": "login",
            "status": "running",
            "started_at": now - 15,
            "finished_at": None,
            "steps": [{"name": "输入密码", "message": "等待二次验证"}],
            "result": None,
        },
    ]

    monkeypatch.setattr(
        dashboard.browser_manager,
        "get_running_ids",
        lambda: [p_bound_id, p_orphan_id, 9999],
    )
    monkeypatch.setattr(dashboard.automation_job_manager, "list_jobs", lambda: fake_jobs)

    app = FastAPI()
    app.include_router(dashboard.router, prefix="/api/v1")

    def override_db():
        with dashboard_env.session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    token = create_access_token({"sub": "tester"})
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as test_client:
        resp = test_client.get("/api/v1/dashboard")

    assert resp.status_code == 200
    rt = resp.json()["runtime_summary"]
    assert rt["running_browsers"] == 3
    assert rt["running_browser_accounts"] == [
        {"profile_id": p_bound_id, "account_id": acct_id, "email": "runner@example.com"},
        {"profile_id": p_orphan_id, "account_id": None, "email": "Standalone Profile"},
        {"profile_id": 9999, "account_id": None, "email": "Profile #9999"},
    ]
    assert rt["running_jobs"] == 1
    assert [j["job_id"] for j in rt["recent_jobs"]] == ["job-newer", "job-older"]
    assert rt["recent_jobs"][0]["account_email"] == "runner@example.com"
    assert rt["recent_jobs"][0]["current_step"] == "输入密码"
    assert rt["recent_jobs"][0]["message"] == "等待二次验证"
    assert rt["recent_jobs"][0]["duration_ms"] >= 14000
    assert rt["recent_jobs"][1]["message"] == "已验证美国地区"
    assert rt["recent_jobs"][1]["duration_ms"] == 25000
    assert datetime.fromisoformat(rt["recent_jobs"][0]["started_at"]).tzinfo is not None
