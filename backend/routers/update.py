"""版本更新提示与容器内安全重启前置检查。"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel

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
    """由前端点击触发宿主机安全更新，不在请求线程内执行重建。"""

    response.headers["Cache-Control"] = "no-store"
    current = get_update_operation()
    if current["active"]:
        return UpdateOperationResponse(**current)

    readiness = collect_update_readiness()
    if readiness["busy"]:
        labels = {
            "automation_jobs": "自动化任务",
            "batch_change": "批量改密任务",
            "batch_signout": "批量登出任务",
            "browser_busy": "占用中的浏览器",
            "browser_waiting_manual": "等待人工验证的浏览器",
        }
        reasons = "、".join(labels.get(item, item) for item in readiness["reasons"])
        raise HTTPException(
            status_code=409,
            detail=f"当前仍有运行中的操作：{reasons}。请等待任务结束后再更新。",
        )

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
