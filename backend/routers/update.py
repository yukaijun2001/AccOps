"""版本更新提示与容器内安全重启前置检查。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel

from deps import verify_token
from services.update_readiness import collect_update_readiness
from services.update_status import get_update_status

router = APIRouter(
    prefix="/update",
    tags=["版本更新"],
    dependencies=[Depends(verify_token)],
)
readiness_router = APIRouter(prefix="/update", tags=["版本更新"])


class UpdateStatusResponse(BaseModel):
    status: Literal["ok", "unknown"]
    branch: str
    deployed_sha: str
    latest_sha: str
    update_available: bool
    checked_at: str
    last_attempt_at: str


class UpdateReadinessResponse(BaseModel):
    busy: bool
    reasons: list[str]
    counts: dict[str, int]


@router.get("/status", response_model=UpdateStatusResponse)
def update_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return UpdateStatusResponse(**get_update_status())


def require_loopback(request: Request) -> None:
    """只允许容器内本机进程（安全更新脚本）读取任务繁忙状态。"""

    peer = request.client.host if request.client else ""
    if peer not in {"127.0.0.1", "::1", "::ffff:127.0.0.1"}:
        raise HTTPException(403, "仅允许容器内本机访问更新空闲检查。")


@readiness_router.get(
    "/readiness",
    response_model=UpdateReadinessResponse,
    dependencies=[Depends(require_loopback)],
)
def update_readiness(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return UpdateReadinessResponse(**collect_update_readiness())
