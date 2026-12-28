"""依赖注入 - 集中管理 FastAPI 依赖项"""
from datetime import UTC, datetime, timedelta

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import jwt
from sqlalchemy.orm import Session

import config
from models.database import get_db
from services.account import AccountService
from services.auth import AuthService
from services.group import GroupService
from services.tag import TagService

security = HTTPBearer()

_INTERNAL_TOKEN_SCOPES = {"vnc", "browser_cdp"}


def _is_access_token_payload(payload: dict) -> bool:
    """普通登录令牌不能携带内部受作用域令牌的 scope。"""
    return payload.get("scope") not in _INTERNAL_TOKEN_SCOPES


class AppState:
    """应用运行时状态"""

    def __init__(self):
        self.logged_in: bool = False


# 由 router 登录时设置
state: AppState = AppState()


# ---- Service 依赖（每次请求独立 Session）----

def get_auth_service(db: Session = Depends(get_db)) -> AuthService:
    return AuthService(db)


def get_account_service(db: Session = Depends(get_db)) -> AccountService:
    return AccountService(db)


def get_group_service(
    db: Session = Depends(get_db),
    account_service: AccountService = Depends(get_account_service),
) -> GroupService:
    return GroupService(db, account_service)


def get_tag_service(db: Session = Depends(get_db)) -> TagService:
    return TagService(db)


# ---- 认证依赖 ----

def verify_token(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """校验 JWT Token"""
    try:
        payload = jwt.decode(
            credentials.credentials,
            config.SECRET_KEY,
            algorithms=[config.ALGORITHM],
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token 已过期")
    except jwt.JWTError:
        raise HTTPException(status_code=401, detail="无效的 Token")
    if not _is_access_token_payload(payload):
        raise HTTPException(status_code=401, detail="无效的 Token")
    return payload


# ---- Token 工具 ----

def create_access_token(data: dict) -> str:
    to_encode = data.copy()
    expire = datetime.now(UTC) + timedelta(minutes=config.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    return jwt.encode(to_encode, config.SECRET_KEY, algorithm=config.ALGORITHM)


def verify_ws_token(token: str) -> bool:
    """校验 WebSocket 连接的 Token (query param)"""
    try:
        payload = jwt.decode(token, config.SECRET_KEY, algorithms=[config.ALGORITHM])
        return _is_access_token_payload(payload)
    except Exception:
        return False


def create_vnc_token(
    expires_minutes: int = 15,
    *,
    profile_id: int | None = None,
    focus_lease_id: str | None = None,
) -> str:
    """签发仅用于 noVNC WebSocket 代理的短期受限 Token。

    profile_id / focus_lease_id 用于把 WebSocket 连接绑定到本次人工操作的目标
    浏览器窗口。远程桌面连接存活期间，后端据此持续恢复目标窗口焦点，防止并发
    启动的其他浏览器把人工验证窗口挤到后台。
    """
    expire = datetime.now(UTC) + timedelta(minutes=max(1, expires_minutes))
    payload: dict = {"sub": "vnc", "scope": "vnc", "exp": expire}
    if profile_id is not None:
        payload["profile_id"] = int(profile_id)
    if focus_lease_id:
        payload["focus_lease_id"] = str(focus_lease_id)
    return jwt.encode(
        payload,
        config.SECRET_KEY,
        algorithm=config.ALGORITHM,
    )


def decode_vnc_token(token: str) -> dict | None:
    """校验并返回 noVNC WebSocket 专用 Token 内容；无效时返回 None。"""
    try:
        payload = jwt.decode(token, config.SECRET_KEY, algorithms=[config.ALGORITHM])
        return payload if payload.get("scope") == "vnc" else None
    except Exception:
        return None


def verify_vnc_token(token: str) -> bool:
    """校验 noVNC WebSocket 专用 Token。"""
    return decode_vnc_token(token) is not None


def create_browser_cdp_token(
    expires_minutes: int = 5,
    *,
    profile_id: int,
    viewer_id: str,
) -> str:
    """签发桌面端浏览器画面 WebSocket 的一次性短期令牌。"""
    expire = datetime.now(UTC) + timedelta(minutes=max(1, expires_minutes))
    payload = {
        "sub": "browser_cdp",
        "scope": "browser_cdp",
        "profile_id": int(profile_id),
        "viewer_id": str(viewer_id),
        "exp": expire,
    }
    return jwt.encode(payload, config.SECRET_KEY, algorithm=config.ALGORITHM)


def decode_browser_cdp_token(token: str) -> dict | None:
    """校验并返回桌面浏览器画面专用 Token；其他令牌一律返回 None。"""
    try:
        payload = jwt.decode(token, config.SECRET_KEY, algorithms=[config.ALGORITHM])
        if payload.get("scope") != "browser_cdp":
            return None
        profile_id = payload.get("profile_id")
        viewer_id = payload.get("viewer_id")
        if (
            not isinstance(profile_id, int)
            or isinstance(profile_id, bool)
            or profile_id <= 0
            or not isinstance(viewer_id, str)
            or not viewer_id
        ):
            return None
        return payload
    except Exception:
        return None
