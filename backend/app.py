"""应用工厂 - FastAPI 应用 (RPC 版)"""

import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

import config
from core.spa import SPAStaticFiles
from routers import (
    accounts,
    auth,
    automation,
    automation_ws,
    browser,
    cliproxy,
    dashboard,
    environment,
    groups,
    onboarding,
    payments,
    settings,
    sms,
    tags,
    update,
    vnc,
)


def _app_version() -> str:
    """优先使用桌面主进程注入的版本，Web/源码运行则读取仓库 VERSION。"""
    configured = os.environ.get("ACCOPS_APP_VERSION", "").strip()
    if configured:
        return configured[:64]
    candidates = []
    if getattr(sys, "frozen", False):
        candidates.append(Path(getattr(sys, "_MEIPASS", "")) / "VERSION")
    candidates.append(Path(__file__).resolve().parents[1] / "VERSION")
    for candidate in candidates:
        try:
            value = candidate.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if value:
            return value[:64]
    return "0.0.0"


@asynccontextmanager
async def lifespan(app: FastAPI):
    from services.automation.device_signout_batch import device_signout_batch_manager
    from services.automation.job_manager import automation_job_manager
    from services.automation.password_batch import password_batch_manager
    from services.browser import browser_manager
    from services.storage_maintenance import storage_maintenance

    state = app.state.environment = environment.EnvironmentState()
    state.initialize()
    storage_maintenance.start()
    try:
        yield
    finally:
        await storage_maintenance.stop()
        state.code_file.unlink(missing_ok=True)
        await device_signout_batch_manager.shutdown()
        await password_batch_manager.shutdown()
        await automation_job_manager.shutdown()
        await browser_manager.stop_all()


def create_app() -> FastAPI:
    app = FastAPI(title="谷歌账号管理器 (RPC)", version=_app_version(), lifespan=lifespan)

    app.add_middleware(
        CORSMiddleware,
        allow_origins=config.CORS_ORIGINS,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        # FastAPI 默认的 422 会回显输入，包括连接串、恢复码和密钥。
        if request.url.path.endswith("/form-submit"):
            return JSONResponse(status_code=422, content={"detail": "表单提交字段或格式不正确。"})
        if request.url.path.endswith(("/environment/setup", "/settings/environment")):
            return JSONResponse(status_code=422, content={"detail": "环境配置字段或格式不正确。"})
        return await request_validation_exception_handler(request, exc)

    app.include_router(environment.router, prefix="/api/v1")
    business = APIRouter(dependencies=[Depends(environment.require_ready)])
    business.include_router(auth.router)
    business.include_router(dashboard.router)
    business.include_router(accounts.router)
    business.include_router(groups.router)
    business.include_router(onboarding.router)
    business.include_router(browser.router)
    business.include_router(automation.router)
    business.include_router(automation_ws.ws_router)
    business.include_router(payments.router)
    business.include_router(settings.router)
    business.include_router(sms.router)
    business.include_router(tags.router)
    business.include_router(update.router)
    business.include_router(update.readiness_router)
    business.include_router(cliproxy.router)
    business.include_router(vnc.router)
    business.include_router(vnc.assets_router)
    business.include_router(vnc.ws_router)
    app.include_router(business, prefix="/api/v1")

    frontend_dist = os.environ.get("ACCOPS_FRONTEND_DIST", "").strip()
    if frontend_dist:
        dist_path = Path(frontend_dist).expanduser().resolve()
        if not (dist_path / "index.html").is_file():
            raise RuntimeError(f"ACCOPS_FRONTEND_DIST 缺少 index.html：{dist_path}")
        # 该挂载位于所有 API/WebSocket 路由之后，只接管页面与静态资源。
        app.mount(
            "/",
            SPAStaticFiles(directory=dist_path, html=True),
            name="frontend",
        )
    return app


app = create_app()
