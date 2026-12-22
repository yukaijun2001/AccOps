"""新手引导路由 - 获取实时上手进度、执行环境自检、保存引导显示偏好"""
from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from deps import verify_token
from models.database import get_db
from services.onboarding import (
    get_onboarding_state,
    run_environment_self_check,
    set_onboarding_dismissed,
)

router = APIRouter(prefix="/onboarding", tags=["新手引导"], dependencies=[Depends(verify_token)])


class OnboardingStateUpdate(BaseModel):
    dismissed: bool


@router.get("")
def read_onboarding(db: Session = Depends(get_db)):
    """获取新设备实时新手引导状态与上手清单"""
    return get_onboarding_state(db)


@router.post("/self-check")
async def trigger_self_check(db: Session = Depends(get_db)):
    """一键检测数据库、内置浏览器与 Google 连通性"""
    return await run_environment_self_check(db)


@router.put("/state")
def update_onboarding_state(
    body: OnboardingStateUpdate,
    db: Session = Depends(get_db),
):
    """隐藏或恢复仪表盘新手引导卡片"""
    set_onboarding_dismissed(body.dismissed)
    return get_onboarding_state(db)
