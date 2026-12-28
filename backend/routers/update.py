"""版本更新提示与容器内强制更新入口。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

import config
from deps import verify_token
from services.update_apply import (
    UpdateNotAvailableError,
    UpdateRequestError,
    get_update_operation,
    request_update,
)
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


class UpdateOperationResponse(BaseModel):
    active: bool
    status: Literal["idle", "queued", "running", "completed", "failed"]
    phase: str
    request_id: str
    target_sha: str
    deployed_sha: str
    message: str
    updated_at: str


@router.get("/status", response_model=UpdateStatusResponse)
def update_status(response: Response):
    response.headers["Cache-Control"] = "no-store"
    return UpdateStatusResponse(**get_update_status())


@router.get("/operation", response_model=UpdateOperationResponse)
def update_operation(
    response: Response,
    request_id: str = Query(default="", max_length=64),
):
    response.headers["Cache-Control"] = "no-store"
    return UpdateOperationResponse(**get_update_operation(request_id))


@router.post("/apply", response_model=UpdateOperationResponse)
def apply_update(response: Response):
    """由前端点击触发宿主机强制更新，立即停止现有站点并异步执行重建。"""

    response.headers["Cache-Control"] = "no-store"
    if config.DESKTOP:
        raise HTTPException(
            status_code=409,
            detail="桌面客户端暂不支持通过网页触发源码重建更新。",
        )
    current = get_update_operation()
    if current["active"]:
        return UpdateOperationResponse(**current)

    try:
        operation = request_update()
    except UpdateNotAvailableError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except UpdateRequestError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return UpdateOperationResponse(**operation)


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
