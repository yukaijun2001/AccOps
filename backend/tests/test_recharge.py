"""充值支持检测：HTML 判定、浏览器流程、结果落库与批量接口测试。"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import get_account_service, verify_token
from models.orm import Account, Base
from routers import accounts as accounts_router_module
from services import recharge_probe

SUPPORTED_POPUP_HTML = """
<html><body>
<h1>Start by adding a payment method</h1>
<button>Add card</button>
<button>Add PayPal</button>
<button>Add Venmo</button>
</body></html>
"""


def _make_session_factory():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False)
    return engine, Session


def _patch_session_factory(monkeypatch, Session) -> None:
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

    monkeypatch.setattr(recharge_probe, "get_db_session", fake_get_db_session)


def test_parse_recharge_popup_html_requires_heading_and_payment_option():
    assert recharge_probe.parse_recharge_popup_html(SUPPORTED_POPUP_HTML) is True
    assert recharge_probe.parse_recharge_popup_html("<h1>Start by adding a payment method</h1>") is False
    assert (
        recharge_probe.parse_recharge_popup_html(
            "<h1>Start by adding a payment method</h1><button>Redeem code</button>"
        )
        is False
    )
    assert (
        recharge_probe.parse_recharge_popup_html(
            r"\u003ch1\u003eStart by adding a payment method\u003c/h1\u003e"
            r"<button>Add Cash App Pay</button>"
        )
        is True
    )
    assert recharge_probe.parse_recharge_popup_html("<div>We couldn't add this offer to your account</div>") is False


def test_persist_result_updates_account_fields(monkeypatch):
    engine, Session = _make_session_factory()
    _patch_session_factory(monkeypatch, Session)
    try:
        with Session() as db:
            account = Account(email="probe@example.com")
            db.add(account)
            db.commit()
            account_id = account.id

        checked = datetime(2026, 12, 29, 16, 0, tzinfo=UTC)
        persisted, checked_at = recharge_probe._persist_result(
            account_id,
            status="supported",
            message="Ultra 20x limits 支持充值",
            checked_at=checked,
        )
        assert persisted == "supported"
        assert checked_at.startswith("2026-12-29T16:00:00")

        with Session() as db:
            account = db.get(Account, account_id)
            assert account.recharge_status == "supported"
            assert account.recharge_message == "Ultra 20x limits 支持充值"
            assert account.recharge_checked_at == checked.replace(tzinfo=None)
    finally:
        engine.dispose()


class _FakeElement:
    def __init__(self, page, selector: str):
        self.page = page
        self.selector = selector


class _FakeListener:
    def __init__(self, page):
        self.page = page
        self.started = False
        self.stopped = False

    def start(self, **kwargs):
        self.started = True

    def wait(self, **kwargs):
        if not self.page.start_clicked:
            return False
        return self.page.packet

    def stop(self):
        self.stopped = True


class _FakeTab:
    def __init__(self, packet):
        self.url = "about:blank"
        self.checked = False
        self.start_clicked = False
        self.packet = packet
        self.listen = _FakeListener(self)

    def run_js(self, script: str):
        if "clearMarker" in script:
            return {
                "found": True,
                "checked": self.checked,
                "start_found": True,
                "url": self.url,
            }
        if "innerText" in script or "outerHTML" in script:
            return ""
        return ""

    def ele(self, selector: str, timeout=0):
        return _FakeElement(self, selector)

    def get_frames(self):
        return []


def _patch_browser_helpers(monkeypatch):
    def fake_navigate(page, url, **kwargs):
        page.url = url
        return True

    def fake_click(ele, **kwargs):
        if "data-acc-ultra20x" in ele.selector:
            ele.page.checked = True
        if "data-acc-ultra-start" in ele.selector:
            ele.page.start_clicked = True
        return True

    from services import page_wait

    monkeypatch.setattr(page_wait, "safe_navigate", fake_navigate)
    monkeypatch.setattr(page_wait, "safe_click", fake_click)


def test_probe_recharge_in_tab_captures_eacquire_and_marks_supported(monkeypatch):
    _patch_browser_helpers(monkeypatch)
    packet = SimpleNamespace(
        response=SimpleNamespace(
            body=SUPPORTED_POPUP_HTML,
            status=200,
            headers={},
        )
    )
    tab = _FakeTab(packet)

    outcome = recharge_probe._probe_recharge_in_tab(tab, {})

    assert outcome.status == "supported"
    assert tab.listen.started is True
    assert tab.listen.stopped is True
    assert tab.start_clicked is True


def test_probe_recharge_in_tab_marks_unsupported_when_eacquire_has_no_payment_entry(
    monkeypatch,
):
    _patch_browser_helpers(monkeypatch)
    packet = SimpleNamespace(
        response=SimpleNamespace(
            body="<html><body>We couldn't add this offer to your account</body></html>",
            status=200,
            headers={},
        )
    )
    tab = _FakeTab(packet)

    outcome = recharge_probe._probe_recharge_in_tab(tab, {})

    assert outcome.status == "unsupported"
    assert "未出现添加支付方式入口" in outcome.message


def test_batch_probe_recharges_filters_unknown_and_aggregates(monkeypatch):
    engine, Session = _make_session_factory()
    _patch_session_factory(monkeypatch, Session)
    try:
        with Session() as db:
            db.add_all(
                [
                    Account(email="new@example.com", cookies_json='{"SID":"x"}'),
                    Account(
                        email="done@example.com",
                        cookies_json='{"SID":"y"}',
                        recharge_status="supported",
                    ),
                ]
            )
            db.commit()
            new_id = db.query(Account).filter_by(email="new@example.com").one().id

        seen: list[int] = []

        async def fake_probe(account_id: int):
            seen.append(account_id)
            return recharge_probe._result_payload(
                account_id,
                "new@example.com",
                "supported",
                "支持",
                recharge_status="supported",
            )

        monkeypatch.setattr(recharge_probe, "probe_account_recharge", fake_probe)
        result = asyncio.run(recharge_probe.batch_probe_recharges(only_unknown=True))

        assert seen == [new_id]
        assert result["total"] == 1
        assert result["supported_count"] == 1
        assert result["message"].endswith("支持充值 1")
    finally:
        engine.dispose()


def test_home_address_preflight_blocks_with_login_failure(monkeypatch):
    from services.automation import types as automation_types
    from services.automation.core import home_address_ops

    monkeypatch.setattr(
        home_address_ops,
        "ensure_home_address_removed_sync",
        lambda *args, **kwargs: automation_types.AutomationResult(
            success=False,
            message="Home address 前置检查未通过：登录态已失效",
            error_code=automation_types.ErrorCode.COOKIES_EXPIRED,
        ),
    )

    outcome = recharge_probe._run_home_address_preflight(
        object(),
        profile_id=12,
        email="probe@example.com",
    )

    assert outcome is not None
    assert outcome.status == "auth_expired"
    assert "Home address 前置检查未通过" in outcome.message


def test_home_address_preflight_marks_abandoned_account(monkeypatch):
    from services import account_abandoned
    from services.automation import types as automation_types
    from services.automation.core import home_address_ops

    marked: list[int] = []
    monkeypatch.setattr(
        home_address_ops,
        "ensure_home_address_removed_sync",
        lambda *args, **kwargs: automation_types.AutomationResult(
            success=False,
            message="Google 验证方式中没有 2FA，账号已标记为废弃号",
            error_code=automation_types.ErrorCode.ACCOUNT_ABANDONED,
        ),
    )
    monkeypatch.setattr(
        account_abandoned,
        "mark_account_abandoned_by_profile",
        lambda profile_id: marked.append(profile_id),
    )

    outcome = recharge_probe._run_home_address_preflight(
        object(),
        profile_id=12,
        email="probe@example.com",
    )

    assert outcome is not None
    assert outcome.status == "error"
    assert marked == [12]


def test_batch_probe_recharges_default_has_no_extra_concurrency_cap(monkeypatch):
    engine, Session = _make_session_factory()
    _patch_session_factory(monkeypatch, Session)
    try:
        with Session() as db:
            db.add_all([Account(email=f"parallel-{idx}@example.com", cookies_json='{"SID":"x"}') for idx in range(4)])
            db.commit()

        active = 0
        max_active = 0

        async def fake_probe(account_id: int):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            await asyncio.sleep(0.03)
            active -= 1
            return recharge_probe._result_payload(
                account_id,
                f"parallel-{account_id}@example.com",
                "supported",
                "支持",
                recharge_status="supported",
            )

        monkeypatch.setattr(recharge_probe, "probe_account_recharge", fake_probe)
        result = asyncio.run(recharge_probe.batch_probe_recharges(only_unknown=True))

        assert result["total"] == 4
        assert max_active == 4
    finally:
        engine.dispose()


def test_recharge_routes_are_registered():
    app = FastAPI()
    app.include_router(accounts_router_module.router, prefix="/api/v1")
    app.dependency_overrides[verify_token] = lambda: "test-token"

    async def fake_batch(account_ids=None, only_unknown=False):
        return {
            "total": 1,
            "supported_count": 1,
            "unsupported_count": 0,
            "error_count": 0,
            "no_login_count": 0,
            "message": "ok",
            "results": [],
        }

    async def fake_single(account_id: int):
        return recharge_probe._result_payload(
            account_id,
            "single@example.com",
            "supported",
            "支持",
            recharge_status="supported",
        )

    with (
        patch.object(accounts_router_module, "batch_probe_recharges", fake_batch),
        patch.object(accounts_router_module, "probe_account_recharge", fake_single),
    ):

        class _FakeService:
            def get_by_id(self, account_id: int):
                return {"id": account_id}

        app.dependency_overrides[get_account_service] = lambda: _FakeService()
        client = TestClient(app)
        batch = client.post(
            "/api/v1/accounts/check-recharge",
            json={"account_ids": None, "only_unknown": True},
        )
        assert batch.status_code == 200
        assert batch.json()["supported_count"] == 1

        single = client.post("/api/v1/accounts/42/check-recharge")
        assert single.status_code == 200
        assert single.json()["status"] == "supported"
