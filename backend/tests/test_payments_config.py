"""Payments 账单资料配置 API 测试。"""

from contextlib import contextmanager
from copy import deepcopy
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import services.payment_profile as payment_profile_service
from deps import create_access_token
from models.database import get_db
from models.orm import Account, Base, PaymentProfile
from routers import payments
from services.payment_profile import save_payment_profile_result


def _valid_payload() -> dict:
    return {
        "country": "US",
        "cardholder_name": "Test User",
        "address_line1": "525 Washington Boulevard",
        "address_line2": "",
        "city": "Jersey City",
        "state": "NJ",
        "postal_code": "07310",
        "card_number": "4242 4242 4242 4242",
        "card_cvc": "123",
        "expiry_month": 12,
        "expiry_year": date.today().year + 2,
    }


def _load_profile(payment_env) -> PaymentProfile:
    with payment_env.session_factory() as session:
        return session.query(PaymentProfile).filter(
            PaymentProfile.account_id == payment_env.account_id
        ).one()


@pytest.fixture
def payment_env():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as session:
        account = Account(email="payments@example.com", password="secret")
        session.add(account)
        session.commit()
        session.refresh(account)
        account_id = account.id
    try:
        yield SimpleNamespace(engine=engine, session_factory=session_factory, account_id=account_id)
    finally:
        engine.dispose()


@pytest.fixture
def client(payment_env):
    app = FastAPI()
    app.include_router(payments.router, prefix="/api/v1")

    def override_db():
        with payment_env.session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    token = create_access_token({"sub": "tester"})
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as test_client:
        yield test_client


@pytest.mark.parametrize("method", ["get", "put"])
def test_payment_profile_requires_authentication(payment_env, method):
    app = FastAPI()
    app.include_router(payments.router, prefix="/api/v1")

    def override_db():
        with payment_env.session_factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    payload = _valid_payload() if method == "put" else None

    with TestClient(app) as unauthenticated:
        response = unauthenticated.request(
            method,
            f"/api/v1/payments/profiles/{payment_env.account_id}",
            json=payload,
        )

    assert response.status_code in (401, 403)


def test_get_returns_404_before_configuration(client, payment_env):
    response = client.get(f"/api/v1/payments/profiles/{payment_env.account_id}")

    assert response.status_code == 404
    assert response.json()["detail"] == "付款资料尚未配置"


def test_put_creates_profile_and_get_masks_card(client, payment_env):
    account_id = payment_env.account_id
    payload = _valid_payload()
    payload["state"] = "nj"

    updated = client.put(f"/api/v1/payments/profiles/{account_id}", json=payload)
    fetched = client.get(f"/api/v1/payments/profiles/{account_id}")

    assert updated.status_code == 200
    assert fetched.status_code == 200
    data = fetched.json()
    assert data["account_id"] == account_id
    assert data["configured"] is True
    assert data["country"] == "US"
    assert data["state"] == "NJ"
    assert data["card_last4"] == "4242"
    assert data["has_card"] is True
    assert data["has_cvc"] is True
    assert data["status"] == "configured"
    assert data["payment_method_rejected"] is False
    assert "card_number" not in data
    assert "card_cvc" not in data

    profile = _load_profile(payment_env)
    assert profile.card_number == "4242424242424242"
    assert profile.card_cvc == "123"


def test_put_can_omit_card_fields_when_updating_existing_profile(client, payment_env):
    account_id = payment_env.account_id
    first = _valid_payload()
    assert client.put(f"/api/v1/payments/profiles/{account_id}", json=first).status_code == 200
    with payment_env.session_factory() as session:
        save_payment_profile_result(
            session,
            account_id,
            status="verified",
            payments_profile_id="1234-5678-9012",
        )

    second = deepcopy(first)
    second.pop("card_number")
    second.pop("card_cvc")
    second["city"] = "Newark"
    response = client.put(f"/api/v1/payments/profiles/{account_id}", json=second)

    assert response.status_code == 200
    data = response.json()
    assert data["city"] == "Newark"
    assert data["card_last4"] == "4242"
    assert data["has_card"] is True
    assert data["has_cvc"] is True
    assert data["status"] == "configured"
    assert data["verified_at"] is None
    assert data["payments_profile_id"] == "1234-5678-9012"
    stored = _load_profile(payment_env)
    assert stored.card_number == "4242424242424242"
    assert stored.card_cvc == "123"


def test_put_replaces_card_when_new_values_are_supplied(client, payment_env):
    account_id = payment_env.account_id
    payload = _valid_payload()
    assert client.put(f"/api/v1/payments/profiles/{account_id}", json=payload).status_code == 200

    payload["card_number"] = "5555555555554444"
    payload["card_cvc"] = "9876"
    response = client.put(f"/api/v1/payments/profiles/{account_id}", json=payload)

    assert response.status_code == 200
    assert response.json()["card_last4"] == "4444"
    stored = _load_profile(payment_env)
    assert stored.card_number == "5555555555554444"
    assert stored.card_cvc == "9876"


def test_first_configuration_requires_card_and_cvc(client, payment_env):
    payload = _valid_payload()
    payload.pop("card_number")
    payload.pop("card_cvc")

    response = client.put(f"/api/v1/payments/profiles/{payment_env.account_id}", json=payload)

    assert response.status_code == 400
    assert response.json()["detail"] == "首次配置必须填写卡号和 CVC"


def test_put_fills_default_billing_fields_when_blank(client, payment_env):
    account_id = payment_env.account_id
    payload = {
        "country": "US",
        "cardholder_name": "   ",
        "address_line1": "",
        "address_line2": "",
        "city": " ",
        "state": "",
        "postal_code": "",
        "card_number": "4242 4242 4242 4242",
        "card_cvc": "123",
        "expiry_month": 12,
        "expiry_year": date.today().year + 2,
    }

    response = client.put(f"/api/v1/payments/profiles/{account_id}", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["configured"] is True
    assert data["cardholder_name"] == "Cardholder"
    assert data["address_line1"] == "525 Washington Boulevard"
    assert data["address_line2"] == ""
    assert data["city"] == "Jersey City"
    assert data["state"] == "NJ"
    assert data["postal_code"] == "07310"
    stored = _load_profile(payment_env)
    assert stored.cardholder_name == "Cardholder"
    assert stored.address_line1 == "525 Washington Boulevard"
    assert stored.city == "Jersey City"
    assert stored.state == "NJ"
    assert stored.postal_code == "07310"


def test_put_accepts_two_digit_expiry_year(client, payment_env):
    account_id = payment_env.account_id
    target_year = date.today().year + 2
    short_year = f"{target_year % 100:02d}"
    payload = _valid_payload()
    payload["expiry_year"] = short_year

    response = client.put(f"/api/v1/payments/profiles/{account_id}", json=payload)

    assert response.status_code == 200
    assert response.json()["expiry_year"] == target_year
    assert _load_profile(payment_env).expiry_year == target_year


def test_put_omitted_billing_fields_use_defaults_but_keep_required_card_fields(client, payment_env):
    account_id = payment_env.account_id
    payload = {
        "card_number": "4242424242424242",
        "card_cvc": "123",
        "expiry_month": 12,
        "expiry_year": date.today().year + 2,
    }

    response = client.put(f"/api/v1/payments/profiles/{account_id}", json=payload)

    assert response.status_code == 200
    data = response.json()
    assert data["country"] == "US"
    assert data["cardholder_name"] == "Cardholder"
    assert data["address_line1"] == "525 Washington Boulevard"
    assert data["city"] == "Jersey City"
    assert data["state"] == "NJ"
    assert data["postal_code"] == "07310"


@pytest.mark.parametrize("field", ["expiry_month", "expiry_year"])
def test_put_requires_expiry_fields(client, payment_env, field):
    payload = _valid_payload()
    payload.pop(field)

    response = client.put(f"/api/v1/payments/profiles/{payment_env.account_id}", json=payload)

    assert response.status_code == 422


def test_put_missing_account_returns_404(client):
    response = client.put("/api/v1/payments/profiles/99999", json=_valid_payload())

    assert response.status_code == 404
    assert response.json()["detail"] == "账号不存在"


def test_mark_payment_profile_closed_clears_old_profile_state(payment_env, monkeypatch):
    with payment_env.session_factory() as session:
        profile = PaymentProfile(
            account_id=payment_env.account_id,
            country="US",
            cardholder_name="Test User",
            address_line1="1 Main Street",
            city="Jersey City",
            state="NJ",
            postal_code="07310",
            card_number="4242424242424242",
            card_cvc="123",
            card_last4="4242",
            expiry_month=12,
            expiry_year=date.today().year + 2,
            payments_profile_id="1111-2222-3333",
            status="failed",
            payment_method_rejected=True,
            provider_error_code="declined",
        )
        session.add(profile)
        session.commit()

    @contextmanager
    def fake_db_session():
        with payment_env.session_factory() as session:
            yield session

    monkeypatch.setattr(payment_profile_service, "get_db_session", fake_db_session)

    assert payment_profile_service.mark_payment_profile_closed(payment_env.account_id) is True
    with payment_env.session_factory() as session:
        stored = (
            session.query(PaymentProfile)
            .filter(PaymentProfile.account_id == payment_env.account_id)
            .one()
        )
        assert stored.status == "closed"
        assert stored.payments_profile_id == ""
        assert stored.payment_method_rejected is False
        assert stored.provider_error_code == ""
        assert stored.verified_at is not None
        account = session.get(Account, payment_env.account_id)
        assert account.region_code == "NONE"
        assert account.region_source == "verified"
        assert account.region_profile_id == ""
        assert account.region_verified_at is not None

    with payment_env.session_factory() as session:
        account_without_profile = Account(
            email="no-payment-profile@example.com",
            password="secret",
        )
        session.add(account_without_profile)
        session.commit()
        account_without_profile_id = account_without_profile.id

    assert payment_profile_service.mark_payment_profile_closed(
        account_without_profile_id
    ) is True
    with payment_env.session_factory() as session:
        account = session.get(Account, account_without_profile_id)
        assert account.region_code == "NONE"
        assert account.region_source == "verified"

    assert payment_profile_service.mark_payment_profile_closed(99999) is False


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("country", "CA"),
        ("state", "California"),
        ("state", "C1"),
        ("postal_code", "1234"),
        ("postal_code", "12345-67"),
        ("card_number", "4242424242424241"),
        ("card_number", "4242"),
        ("card_number", "4242-abcd-4242-4242"),
        ("card_cvc", "12"),
        ("card_cvc", "12x"),
        ("expiry_month", 13),
        ("expiry_year", date.today().year - 1),
    ],
)
def test_put_validates_payment_fields(client, payment_env, field, bad_value):
    payload = _valid_payload()
    payload[field] = bad_value

    response = client.put(f"/api/v1/payments/profiles/{payment_env.account_id}", json=payload)

    assert response.status_code == 422


def test_put_rejects_unknown_fields(client, payment_env):
    payload = _valid_payload()
    payload["unexpected"] = "value"

    response = client.put(f"/api/v1/payments/profiles/{payment_env.account_id}", json=payload)

    assert response.status_code == 422
