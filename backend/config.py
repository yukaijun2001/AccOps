"""启动配置独立于业务库。首次从旧环境导入，之后只读取本机保存的配置。"""

import json
import os
import secrets
import tempfile
from collections.abc import Mapping
from ipaddress import IPv4Address
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, field_validator, model_validator

import platform_paths

ROOT = Path(__file__).resolve().parents[1]
DOCKER = os.environ.get("ACCOPS_DOCKER") == "1"
DESKTOP = platform_paths.desktop_enabled()
DATA_DIR = platform_paths.data_dir()
RUNTIME_DIR = platform_paths.runtime_dir(ROOT / ".accops")
ALGORITHM = "HS256"


def default_origins(port: int) -> list[str]:
    return [f"http://localhost:{port}", f"http://127.0.0.1:{port}"]


def new_secret() -> str:
    return secrets.token_urlsafe(48)


class Environment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    host: str = "127.0.0.1"
    port: int = Field(17893, ge=1, le=65535)
    frontend_port: int = Field(17894, ge=1, le=65535)
    cors_origins: list[str] = Field(default_factory=list, max_length=100)
    token_expire_minutes: int = Field(480, ge=1, le=525600)
    database_url: str = Field("", repr=False, max_length=8192)
    secret_key: str = Field(default_factory=new_secret, repr=False, min_length=32, max_length=4096)
    oauth_client_id: str = Field("", max_length=1024)
    oauth_client_secret: str = Field("", repr=False, max_length=4096)

    @field_validator("host")
    @classmethod
    def validate_host(cls, value: str) -> str:
        return "localhost" if value == "localhost" else str(IPv4Address(value))

    @field_validator("cors_origins")
    @classmethod
    def validate_origins(cls, origins: list[str]) -> list[str]:
        result = []
        for origin in origins:
            url = HttpUrl(origin)
            if (
                not origin.lower().startswith(("https://", "http://"))
                or url.username
                or url.password
                or url.path != "/"
                or url.query is not None
                or url.fragment is not None
                or "*" in origin
                or any(c.isspace() for c in origin)
            ):
                raise ValueError("CORS 必须为 HTTP(S) 来源，不能含路径、凭据或通配符")
            result.append(str(url).rstrip("/"))
        return list(dict.fromkeys(result))

    @field_validator("secret_key")
    @classmethod
    def validate_secret(cls, value: str) -> str:
        if len(value.strip()) < 32:
            raise ValueError("签名密钥不得少于 32 个字符")
        return value

    @model_validator(mode="after")
    def validate_ports(self):
        if not DESKTOP and self.port == self.frontend_port:
            raise ValueError("前后端端口不能相同")
        # 空数组表示自动随前端端口变化，避免把旧的默认来源固化。
        if self.cors_origins == default_origins(self.frontend_port):
            self.cors_origins = []
        return self

    @property
    def origins(self) -> list[str]:
        return self.cors_origins or default_origins(self.frontend_port)


def load_environment(runtime: Path, dotenv: Path, env: Mapping[str, str]) -> Environment:
    saved = runtime / "environment.json"
    if env.get("ACCOPS_DOCKER") == "1":
        # 内网服务及凭据始终由 Compose 提供，不从配置卷或宿主机 .env 载入。
        values = json.loads(saved.read_text(encoding="utf-8")) if saved.is_file() else {}
        values.update(host="0.0.0.0", port=17893, database_url=env.get("GAM_DATABASE_URL", ""))
        return Environment.model_validate(values)
    if saved.is_file():
        return Environment.model_validate_json(saved.read_text(encoding="utf-8"))

    values = {}
    if dotenv.is_file():
        for line in dotenv.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.strip().partition("=")
            if sep and key.startswith("GAM_"):
                value = value.strip()
                if len(value) >= 2 and value[0] in ("'", '"') and value[0] == value[-1]:
                    value = value[1:-1]
                values[key.strip()] = value
    values.update(env)
    key = values.get("GAM_SECRET_KEY", "")
    return Environment(
        host=values.get("GAM_HOST", "127.0.0.1"),
        port=int(values.get("GAM_PORT", "17893")),
        frontend_port=int(values.get("GAM_FRONTEND_PORT", values.get("VITE_DEV_PORT", "17894"))),
        cors_origins=[o.strip() for o in values.get("GAM_CORS_ORIGINS", "").split(",") if o.strip()],
        token_expire_minutes=int(values.get("GAM_TOKEN_EXPIRE_MINUTES", "480")),
        database_url=values.get("GAM_DATABASE_URL", "").strip(),
        secret_key=key if len(key.strip()) >= 32 else new_secret(),
        oauth_client_id=values.get("GAM_OAUTH_CLIENT_ID", ""),
        oauth_client_secret=values.get("GAM_OAUTH_CLIENT_SECRET", ""),
    )


def write_private(path: Path, content: str) -> None:
    """同目录原子替换，临时文件和最终文件均仅当前用户可读写。"""
    platform_paths.ensure_private_dir(path.parent)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False) as temp:
        name = Path(temp.name)
        try:
            temp.write(content)
            temp.flush()
            os.fsync(temp.fileno())
            os.replace(name, path)
        finally:
            name.unlink(missing_ok=True)


def save_environment(settings: Environment) -> None:
    values = settings.model_dump(exclude={"database_url", "host", "port"} if DOCKER else set())
    write_private(RUNTIME_DIR / "environment.json", json.dumps(values, indent=2, ensure_ascii=False))


# 只读本地文件，不在 import 阶段连接数据库或修改进程环境。
ACTIVE = load_environment(RUNTIME_DIR, ROOT / "backend/.env", os.environ)
HOST = Environment.validate_host(os.environ.get("BACKEND_HOST", ACTIVE.host))
PROXY_HOST = "127.0.0.1" if HOST in ("0.0.0.0", "localhost") else HOST
PORT = int(os.environ.get("BACKEND_PORT", ACTIVE.port))
FRONTEND_PORT = int(os.environ.get("FRONTEND_PORT", ACTIVE.frontend_port))
if not (1 <= PORT <= 65535 and 1 <= FRONTEND_PORT <= 65535):
    raise ValueError("前后端端口必须为 1 至 65535 之间的整数")
if not DESKTOP and PORT == FRONTEND_PORT:
    raise ValueError("前后端端口必须为 1 至 65535 之间的不同整数")
CORS_ORIGINS = ACTIVE.cors_origins or default_origins(FRONTEND_PORT)
DATABASE_URL = ACTIVE.database_url
SECRET_KEY = ACTIVE.secret_key
ACCESS_TOKEN_EXPIRE_MINUTES = ACTIVE.token_expire_minutes
