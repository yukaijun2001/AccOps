"""数据库之外的启动设置。仅首次连接/恢复会在当前进程绑定数据库。"""

import logging
import secrets
import socket
from threading import Lock

from fastapi import APIRouter, HTTPException, Request, Response, WebSocketException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import create_engine, make_url, pool
from sqlalchemy.exc import ArgumentError
from starlette.requests import HTTPConnection

import config
from models import database
from services import runtime_config

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/environment", tags=["环境初始化"])
settings_router = APIRouter(prefix="/environment")
DB_ERROR = "数据库连接或初始化失败，请检查 PostgreSQL 服务、连接地址、权限及迁移状态。"


class SetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    database_url: str = ""
    recovery_code: str = ""


def _check_url(value: str) -> None:
    # 只传递 TCP PostgreSQL URL，不把用户输入当任意 SQLAlchemy 驱动或 libpq 文件参数。
    try:
        url = make_url(value)
        valid = (
            url.drivername in ("postgresql", "postgresql+psycopg2")
            and url.host
            and not any(c in url.host for c in "/,%@")
            and (url.port is None or 1 <= url.port <= 65535)
            and url.database
            and not any(c.isspace() for c in value)
            and "#" not in value
            and set(url.query) <= {"sslmode", "application_name"}
            and all(isinstance(v, str) for v in url.query.values())
        )
    except (ValueError, TypeError, ArgumentError):
        valid = False
    if not valid:
        raise HTTPException(
            422, "请填写 PostgreSQL 连接地址，包含主机和库名；可选参数仅支持 sslmode、application_name。"
        )


def _test_connection(value: str) -> None:
    """运行中的服务仅探测新配置，不迁移、不换池。"""
    try:
        engine = create_engine(value, poolclass=pool.NullPool, connect_args={"connect_timeout": 5})
        with engine.connect() as conn:
            if not conn.exec_driver_sql(
                "SELECT 1 WHERE has_schema_privilege(current_schema(), 'USAGE') AND "
                "(has_schema_privilege(current_schema(), 'CREATE') OR has_table_privilege(to_regclass('config'), 'SELECT'))"
            ).scalar():
                raise ValueError("缺少数据库权限")
    except Exception as exc:
        logger.warning("候选数据库连接检查失败：%s", type(exc).__name__)
        raise HTTPException(400, "连接新数据库失败，请检查连接信息和数据库权限。") from None


def _check_bind(host: str, port: int) -> None:
    """仅测试可绑定性，不监听；实际启动仍可能有端口竞争。"""
    try:
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind((host, port))
    except OSError:
        raise HTTPException(422, f"无法绑定 {host}:{port}，请检查本机地址、端口占用和权限。") from None


def _check_network(previous: config.Environment, candidate: config.Environment) -> None:
    if config.DOCKER:
        # 宿主机端口由 Compose 发布，容器内 bind 无法验证该端口。
        return
    if candidate.host != previous.host:
        _check_bind(candidate.host, 0)
    running_ports = {config.PORT, config.FRONTEND_PORT}
    if candidate.port != previous.port and candidate.port not in running_ports:
        _check_bind(candidate.host, candidate.port)
    if candidate.frontend_port != previous.frontend_port and candidate.frontend_port not in running_ports:
        _check_bind("127.0.0.1", candidate.frontend_port)


def _save(settings: config.Environment) -> None:
    try:
        config.save_environment(settings)
    except OSError:
        raise HTTPException(500, "配置保存失败，请检查 .accops 目录权限和剩余空间。") from None


class EnvironmentState:
    def __init__(self):
        self.saved = config.ACTIVE
        self.ready = False
        self.recovery_code = ""
        self.code_file = config.RUNTIME_DIR / "recovery-code"
        self.lock = Lock()

    def initialize(self):
        self.code_file.unlink(missing_ok=True)
        if config.DOCKER and not self.saved.database_url:
            raise RuntimeError("PostgreSQL 容器连接配置缺失，请检查后端容器入口。")
        if self.saved.database_url:
            try:
                self.activate(self.saved)
            except HTTPException as exc:
                logger.warning("%s 请在本机环境配置页面恢复连接。", exc.detail)
                self.recovery_code = secrets.token_urlsafe(24)
                config.write_private(self.code_file, self.recovery_code)

    def activate(self, settings: config.Environment):
        _check_url(settings.database_url)
        try:
            database.run_migrations(settings.database_url)
        except Exception as exc:
            logger.warning("数据库初始化失败：%s", type(exc).__name__)
            raise HTTPException(400, DB_ERROR) from None
        if settings != self.saved or not (config.RUNTIME_DIR / "environment.json").exists():
            _save(settings)
        database.configure_database(settings.database_url)
        runtime_config.invalidate()
        self.saved = config.ACTIVE = settings
        config.DATABASE_URL = settings.database_url
        config.SECRET_KEY = settings.secret_key
        self.code_file.unlink(missing_ok=True)
        self.recovery_code = ""
        self.ready = True

    def status(self):
        configured = bool(self.saved.database_url)
        return {
            "ready": self.ready,
            "configured": configured,
            "docker": config.DOCKER,
            "desktop": config.DESKTOP,
            "message": "" if self.ready else (DB_ERROR if configured else "请先设置数据库连接。"),
        }

    def settings(self):
        saved = self.saved
        return {
            "docker": config.DOCKER,
            "desktop": config.DESKTOP,
            "host": saved.host,
            "port": saved.port,
            "frontend_port": saved.frontend_port,
            "cors_origins": saved.origins,
            "token_expire_minutes": saved.token_expire_minutes,
            "oauth_client_id": saved.oauth_client_id,
            "database_configured": bool(saved.database_url),
            "secret_key_configured": bool(saved.secret_key),
            "oauth_client_secret_configured": bool(saved.oauth_client_secret),
            "restart_required": saved != config.ACTIVE,
        }


def require_ready(conn: HTTPConnection) -> None:
    state = getattr(conn.app.state, "environment", None)
    if state is not None and not state.ready:
        if conn.scope["type"] == "websocket":
            raise WebSocketException(code=1013)
        raise HTTPException(503, "服务尚未连接数据库，请先完成环境配置。")


def require_local(request: Request) -> None:
    peer = request.client.host if request.client else ""
    origin = request.headers.get("origin")
    if config.DOCKER:
        # 仅信任 Compose 前端的 TCP 来源；不能把任意内网地址、客户端声明的代理头视为本机。
        try:
            peers = socket.gethostbyname_ex("frontend")[2]
        except OSError:
            peers = []
        host = request.headers.get("host", "")
        hosts = {f"127.0.0.1:{config.FRONTEND_PORT}", f"localhost:{config.FRONTEND_PORT}"}
        if config.FRONTEND_PORT == 80:
            hosts.update({"127.0.0.1", "localhost"})
        if peer not in peers or host not in hosts or (origin is not None and origin != f"http://{host}"):
            raise HTTPException(403, "请从启动脚本显示的 Docker 前端地址进行初始化。")
        return

    local_hosts = {"127.0.0.1", "localhost", config.PROXY_HOST}
    hosts = {f"{host}:{port}" for host in local_hosts for port in (config.PORT, config.FRONTEND_PORT)}
    if 80 in (config.PORT, config.FRONTEND_PORT):
        hosts.update(local_hosts)
    if (
        (peer not in local_hosts and peer != "::1")
        or request.headers.get("host") not in hosts
        or (origin is not None and origin not in {f"http://{host}" for host in hosts})
    ):
        raise HTTPException(403, "请从本机启动脚本显示的地址打开配置页。")


@router.get("/status")
def get_status(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.environment.status()


@router.post("/setup")
def setup(req: SetupRequest, request: Request):
    require_local(request)
    state: EnvironmentState = request.app.state.environment
    with state.lock:
        if state.ready:
            raise HTTPException(409, "已完成初始化，请登录后在环境配置中修改。")
        if config.DOCKER and req.database_url:
            raise HTTPException(422, "PostgreSQL 连接由 Docker Compose 管理。")
        if state.saved.database_url and (
            not state.recovery_code
            or not secrets.compare_digest(req.recovery_code.encode(), state.recovery_code.encode())
        ):
            raise HTTPException(403, "恢复码不正确，请使用本次启动时显示的恢复码。")
        url = req.database_url.strip() or state.saved.database_url
        if not url or len(url) > 8192:
            raise HTTPException(422, "请填写有效的数据库连接地址。")
        candidate = state.saved
        if url != candidate.database_url:
            key = config.new_secret() if candidate.database_url else candidate.secret_key
            candidate = candidate.model_copy(update={"database_url": url, "secret_key": key})
        state.activate(candidate)
        return state.status()


@settings_router.get("")
def read_environment(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    return request.app.state.environment.settings()


@settings_router.put("")
def update_environment(update: dict, request: Request):
    state: EnvironmentState = request.app.state.environment
    with state.lock:
        if config.DESKTOP:
            managed_fields = {
                "host",
                "port",
                "frontend_port",
                "cors_origins",
                "database_url",
                "secret_key",
            }
            rejected = sorted(managed_fields.intersection(update))
            if rejected:
                raise HTTPException(
                    409,
                    "桌面客户端的本地服务、数据库与安全密钥由应用托管，不能在网页中修改："
                    + "、".join(rejected),
                )
        if config.DOCKER and {"database_url", "host", "port"}.intersection(update):
            raise HTTPException(422, "后端监听地址和数据库连接由 Docker Compose 管理。")
        for key in ("database_url", "secret_key"):
            if update.get(key) == "":
                update.pop(key)
        try:
            candidate = config.Environment.model_validate({**state.saved.model_dump(), **update})
        except ValidationError as exc:
            error = exc.errors(include_input=False)[0]
            message = {
                "secret_key": "JWT 签名密钥至少 32 个字符。",
                "cors_origins": "CORS 仅允许 HTTP(S) 来源，不能含路径、凭据或通配符。",
                "host": "监听地址必须是 IPv4 地址或 localhost。",
                "port": "后端端口必须为 1 至 65535 之间的整数。",
                "frontend_port": "前端端口必须为 1 至 65535 之间的整数。",
                "token_expire_minutes": "登录有效期必须为 1 至 525600 分钟。",
            }.get(str(error["loc"][0]) if error["loc"] else "", "请检查配置字段与前后端端口，端口不能相同。")
            raise HTTPException(422, message) from None
        _check_network(state.saved, candidate)
        if candidate.database_url != state.saved.database_url:
            _check_url(candidate.database_url)
            _test_connection(candidate.database_url)
            if "secret_key" not in update or candidate.secret_key == config.SECRET_KEY:
                candidate.secret_key = config.new_secret()
        _save(candidate)
        state.saved = candidate
        config.ACTIVE = config.ACTIVE.model_copy(update={"token_expire_minutes": candidate.token_expire_minutes})
        config.ACCESS_TOKEN_EXPIRE_MINUTES = candidate.token_expire_minutes
        return state.settings()
