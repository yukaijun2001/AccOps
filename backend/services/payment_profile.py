"""Google Payments 账单资料的持久化与序列化。"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.orm import Session

from models.database import get_db_session
from models.orm import Account, PaymentProfile
from services.region import REGION_NONE, REGION_SOURCE_VERIFIED

CONFIG_FIELDS = (
    "country",
    "cardholder_name",
    "address_line1",
    "address_line2",
    "city",
    "state",
    "postal_code",
    "card_number",
    "card_cvc",
    "expiry_month",
    "expiry_year",
)

# 账单资料留空时使用的项目默认值（美国）。
# 与前端 frontend/src/features/payments/paymentProfileForm.ts 中的
# DEFAULT_PAYMENT_PROFILE 保持一致。
DEFAULT_PAYMENT_PROFILE: dict[str, str] = {
    "country": "US",
    "cardholder_name": "Cardholder",
    "address_line1": "525 Washington Boulevard",
    "address_line2": "",
    "city": "Jersey City",
    "state": "NJ",
    "postal_code": "07310",
}

BILLING_FIELDS = (
    "country",
    "cardholder_name",
    "address_line1",
    "address_line2",
    "city",
    "state",
    "postal_code",
)


class PaymentProfileNotFoundError(LookupError):
    """账号尚无付款资料。"""


class PaymentProfileIncompleteError(ValueError):
    """首次配置缺少卡号或 CVC。"""


def is_profile_configured(profile: PaymentProfile | None) -> bool:
    """配置是否足以发起 Payments 切换。"""
    if profile is None:
        return False
    return bool(
        profile.country
        and profile.cardholder_name
        and profile.address_line1
        and profile.city
        and profile.state
        and profile.postal_code
        and profile.card_number
        and profile.card_cvc
        and profile.expiry_month
        and profile.expiry_year
    )


def get_payment_profile(db: Session, account_id: int) -> PaymentProfile | None:
    return db.query(PaymentProfile).filter(PaymentProfile.account_id == account_id).first()


def profile_to_dict(profile: PaymentProfile) -> dict[str, Any]:
    """前端响应；不返回完整卡号与 CVC。"""
    return {
        "account_id": profile.account_id,
        "configured": is_profile_configured(profile),
        "country": profile.country,
        "cardholder_name": profile.cardholder_name,
        "address_line1": profile.address_line1,
        "address_line2": profile.address_line2 or "",
        "city": profile.city,
        "state": profile.state,
        "postal_code": profile.postal_code,
        "card_last4": profile.card_last4,
        "has_card": bool(profile.card_number),
        "has_cvc": bool(profile.card_cvc),
        "expiry_month": profile.expiry_month,
        "expiry_year": profile.expiry_year,
        "payments_profile_id": profile.payments_profile_id or "",
        "status": profile.status or "",
        "payment_method_rejected": bool(profile.payment_method_rejected),
        "provider_error_code": profile.provider_error_code or "",
        "verified_at": profile.verified_at.isoformat() if profile.verified_at else None,
        "created_at": profile.created_at.isoformat() if profile.created_at else None,
        "updated_at": profile.updated_at.isoformat() if profile.updated_at else None,
    }


def profile_to_runtime_config(profile: PaymentProfile) -> dict[str, Any]:
    """给 Payments 协议层使用的完整配置。调用方不得直接返回该对象给前端。"""
    return {
        "country": profile.country,
        "cardholder_name": profile.cardholder_name,
        "address_line1": profile.address_line1,
        "address_line2": profile.address_line2 or "",
        "city": profile.city,
        "state": profile.state,
        "postal_code": profile.postal_code,
        "card_number": profile.card_number,
        "card_cvc": profile.card_cvc,
        "card_last4": profile.card_last4,
        "expiry_month": profile.expiry_month,
        "expiry_year": profile.expiry_year,
    }


def upsert_payment_profile(
    db: Session,
    account_id: int,
    data: Mapping[str, Any],
) -> PaymentProfile:
    """新建或更新一账号一行的付款资料。

    卡号、有效期与 CVC 为必填项（已有资料时可省略卡号/CVC 沿用旧值）；
    持卡人姓名、账单地址等字段留空时填充 DEFAULT_PAYMENT_PROFILE 默认值。
    已存在资料时，省略（None/空串）的 card_number 与 card_cvc 沿用原值。
    配置内容发生变化会清空上一次的验证结果，但仍保留最新 Payments profile ID。
    """
    existing = get_payment_profile(db, account_id)
    values = {field: data.get(field) for field in CONFIG_FIELDS}

    for field in BILLING_FIELDS:
        raw = values[field]
        text = "" if raw is None else str(raw).strip()
        if field == "state":
            text = text.upper()
        values[field] = text or DEFAULT_PAYMENT_PROFILE[field]

    values["card_number"] = "" if values["card_number"] is None else str(values["card_number"]).strip()
    values["card_cvc"] = "" if values["card_cvc"] is None else str(values["card_cvc"]).strip()

    if existing is None:
        if not values["card_number"] or not values["card_cvc"]:
            raise PaymentProfileIncompleteError("首次配置必须填写卡号和 CVC")
        profile = PaymentProfile(account_id=account_id, **values)
        profile.card_last4 = str(values["card_number"])[-4:]
        profile.card_number = str(values["card_number"])
        profile.card_cvc = str(values["card_cvc"])
        profile.status = "configured"
        profile.payment_method_rejected = False
        profile.provider_error_code = ""
        profile.payments_profile_id = ""
        db.add(profile)
    else:
        if not values["card_number"]:
            values["card_number"] = existing.card_number
        if not values["card_cvc"]:
            values["card_cvc"] = existing.card_cvc
        if not values["card_number"] or not values["card_cvc"]:
            raise PaymentProfileIncompleteError("首次配置必须填写卡号和 CVC")
        values["card_number"] = str(values["card_number"])
        values["card_cvc"] = str(values["card_cvc"])

        changed = any(getattr(existing, field) != value for field, value in values.items())
        for field, value in values.items():
            setattr(existing, field, value)
        existing.card_last4 = values["card_number"][-4:]
        if changed:
            existing.status = "configured"
            existing.payment_method_rejected = False
            existing.provider_error_code = ""
            existing.verified_at = None
        existing.updated_at = datetime.now(UTC)
        profile = existing

    db.commit()
    db.refresh(profile)
    return profile


def save_payment_profile_result(
    db: Session,
    account_id: int,
    *,
    status: str,
    payments_profile_id: str = "",
    payment_method_rejected: bool = False,
    provider_error_code: str = "",
    verified_at: datetime | None = None,
) -> PaymentProfile:
    """记录一次 Payments 操作结果；由自动化完成回调调用。"""
    profile = get_payment_profile(db, account_id)
    if profile is None:
        raise PaymentProfileNotFoundError("该账号尚未配置付款资料")

    profile.payments_profile_id = payments_profile_id
    profile.status = status
    profile.payment_method_rejected = payment_method_rejected
    profile.provider_error_code = provider_error_code
    profile.verified_at = verified_at
    profile.updated_at = datetime.now(UTC)
    db.commit()
    db.refresh(profile)
    return profile


def record_payment_profile_result(
    account_id: int,
    *,
    status: str,
    payments_profile_id: str = "",
    payment_method_rejected: bool = False,
    provider_error_code: str = "",
    verified_at: datetime | None = None,
) -> PaymentProfile:
    """自动化线程用的独立数据库会话版本。"""
    with get_db_session() as db:
        return save_payment_profile_result(
            db,
            account_id,
            status=status,
            payments_profile_id=payments_profile_id,
            payment_method_rejected=payment_method_rejected,
            provider_error_code=provider_error_code,
            verified_at=verified_at,
        )


def mark_payment_profile_closed(
    account_id: int,
    *,
    closed_at: datetime | None = None,
) -> bool:
    """原子写回关闭结果：profile 置为 closed，账号地区置为 NONE。"""
    with get_db_session() as db:
        account = db.get(Account, account_id)
        if account is None:
            return False
        profile = get_payment_profile(db, account_id)
        now = closed_at or datetime.now(UTC)
        if profile is not None:
            profile.status = "closed"
            profile.payments_profile_id = ""
            profile.payment_method_rejected = False
            profile.provider_error_code = ""
            profile.verified_at = now
            profile.updated_at = now
        account.region_code = REGION_NONE
        account.region_source = REGION_SOURCE_VERIFIED
        account.region_profile_id = ""
        account.region_verified_at = now
        account.updated_at = now
        db.commit()
        return True
