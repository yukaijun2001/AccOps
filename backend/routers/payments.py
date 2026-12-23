"""Google Payments 付款资料配置 API。"""
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session

from deps import verify_token
from models.database import get_db
from models.orm import Account
from models.schemas import PaymentProfileUpdate
from services.browser import browser_manager
from services.payment_profile import (
    PaymentProfileIncompleteError,
    get_payment_profile,
    profile_to_dict,
    upsert_payment_profile,
)

router = APIRouter(
    prefix="/payments",
    tags=["付款配置"],
    dependencies=[Depends(verify_token)],
)


def _require_account(db: Session, account_id: int) -> Account:
    account = db.get(Account, account_id)
    if account is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return account


@router.get("/profiles/{account_id}")
def read_payment_profile(account_id: int, db: Session = Depends(get_db)):
    """获取付款资料；完整卡号与 CVC 不返回。"""
    _require_account(db, account_id)
    browser_manager.touch_activity_by_account(account_id)
    profile = get_payment_profile(db, account_id)
    if profile is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="付款资料尚未配置")
    return profile_to_dict(profile)


@router.put("/profiles/{account_id}")
def update_payment_profile(
    account_id: int,
    data: PaymentProfileUpdate,
    db: Session = Depends(get_db),
):
    """新建或更新美国账单地址与银行卡。

    已配置账号可省略 card_number / card_cvc，后端会沿用数据库中的旧值。
    """
    _require_account(db, account_id)
    browser_manager.touch_activity_by_account(account_id)
    try:
        profile = upsert_payment_profile(db, account_id, data.model_dump())
    except PaymentProfileIncompleteError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return profile_to_dict(profile)
