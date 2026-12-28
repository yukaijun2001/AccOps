"""noVNC 远程桌面静态资源与 JWT 鉴权 WebSocket-to-VNC 代理。

安全设计：
- x11vnc 仅监听容器回环 127.0.0.1:5900，不对外暴露端口。
- 用户必须先通过已鉴权 API `POST /api/v1/vnc/session` 换取短期受限 VNC Token（scope="vnc"）。
- WebSocket 代理 `WS /api/v1/ws/vnc` 强制校验 VNC Token 后再转发至 127.0.0.1:5900。
- 静态资源路由仅映射 `ACCOPS_NOVNC_DIR` 目录内的文件，严格禁止路径穿越。
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import mimetypes
import os
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

import config
from deps import (
    create_browser_cdp_token,
    create_vnc_token,
    decode_browser_cdp_token,
    decode_vnc_token,
    verify_token,
)
from models.database import get_db
from models.orm import BrowserProfile
from services.browser import browser_manager
from services.desktop_cdp import serve_browser_view, viewer_hub

logger = logging.getLogger(__name__)

VNC_HOST = "127.0.0.1"
VNC_SESSION_TTL_MINUTES = 15
BROWSER_CDP_TOKEN_TTL_MINUTES = 5
BROWSER_CDP_PROTOCOL_VERSION = 1
BROWSER_CDP_SUBPROTOCOL = "accops.cdp.v1"
BROWSER_CDP_AUTH_PREFIX = "accops.auth."
# 人工验证时并发浏览器仍可能在启动。半秒一次复核可在不打断已聚焦目标窗口的
# 前提下，把被其他浏览器抢走的焦点尽快切回当前人工会话绑定的窗口。
VNC_FOCUS_REFRESH_SECONDS = 0.5

_EXTRA_MIME_TYPES: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".json": "application/json; charset=utf-8",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
    ".mp3": "audio/mpeg",
    ".oga": "audio/ogg",
}

router = APIRouter(
    prefix="/vnc",
    tags=["远程桌面"],
    dependencies=[Depends(verify_token)],
)
assets_router = APIRouter(tags=["远程桌面"])
ws_router = APIRouter(tags=["远程桌面"])


@dataclass(frozen=True)
class _FocusLease:
    profile_id: int
    lease_id: str


# 同一个 X11 桌面可能被多个 noVNC 连接同时观察。最后一次显式打开的目标会话
# 拥有焦点租约；旧连接不能在新会话打开后把它抢回去。
_focus_session_lock = threading.Lock()
_active_focus_lease: _FocusLease | None = None


class VncSessionRequest(BaseModel):
    profile_id: int | None = None
    account_id: int | None = None


def _get_vnc_port() -> int:
    try:
        port = int(os.environ.get("ACCOPS_VNC_PORT", "5900"))
        if 1 <= port <= 65535:
            return port
    except ValueError:
        pass
    return 5900


def _get_novnc_dir() -> Path:
    return Path(os.environ.get("ACCOPS_NOVNC_DIR", "/usr/share/novnc"))


async def check_vnc_available() -> tuple[bool, str]:
    """检查 noVNC 静态资源与本地 x11vnc 服务是否可用。"""
    novnc_dir = _get_novnc_dir()
    if not (novnc_dir / "vnc.html").is_file():
        return (
            False,
            "当前环境未启用内置 noVNC（仅 Docker 部署内置远程桌面；本地模式请直接查看桌面浏览器窗口）",
        )

    port = _get_vnc_port()
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(VNC_HOST, port),
            timeout=0.5,
        )
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return True, ""
    except OSError:
        return False, f"容器 VNC 服务未就绪 (127.0.0.1:{port} 无法连接)"
    except TimeoutError:
        return False, f"容器 VNC 服务响应超时 (127.0.0.1:{port})"


def _resolve_target_profile_id(db: Session, payload: VncSessionRequest | None) -> int | None:
    if payload is None:
        return None
    if payload.profile_id is not None:
        return payload.profile_id
    if payload.account_id is not None:
        profiles = (
            db.query(BrowserProfile)
            .filter(BrowserProfile.account_id == payload.account_id)
            .all()
        )
        for profile in profiles:
            if browser_manager.is_running(profile.id):
                return profile.id
        if profiles:
            return profiles[-1].id
    return None


def _resolve_desktop_profile_id(payload: VncSessionRequest | None) -> int:
    """桌面端只允许绑定正在运行的浏览器，避免对空窗口或无关进程发输入。"""
    running = [
        instance
        for profile_id in browser_manager.get_running_ids()
        if (instance := browser_manager.get_instance(profile_id)) is not None
    ]

    if payload and payload.profile_id is not None:
        candidates = [
            instance for instance in running if instance.profile_id == payload.profile_id
        ]
    elif payload and payload.account_id is not None:
        candidates = [
            instance for instance in running if instance.account_id == payload.account_id
        ]
    else:
        candidates = list(running)

    candidates = [
        instance for instance in candidates if getattr(instance, "state", "idle") != "busy"
    ]
    if not candidates:
        if payload and (payload.profile_id is not None or payload.account_id is not None):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="目标浏览器当前未运行，或正在自动执行任务；请等待浏览器就绪后重试。",
            )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前没有可显示的人工验证浏览器。",
        )

    waiting = [
        instance for instance in candidates if getattr(instance, "state", "") == "waiting_manual"
    ]
    if waiting:
        candidates = waiting
    if len(candidates) > 1 and not (payload and (payload.profile_id or payload.account_id)):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="当前有多个运行中的浏览器，请从目标账号或批量任务中打开人工验证。",
        )

    return max(
        candidates,
        key=lambda instance: (
            getattr(instance, "manual_since", None) or 0.0,
            getattr(instance, "last_active_at", 0.0) or 0.0,
        ),
    ).profile_id


def _is_allowed_ws_origin(origin: str) -> bool:
    if not origin:
        return True
    if origin in set(config.CORS_ORIGINS):
        return True
    try:
        parsed = urlsplit(origin)
        return parsed.scheme in ("http", "https") and parsed.hostname in ("127.0.0.1", "localhost")
    except ValueError:
        return False


def _activate_focus_lease(profile_id: int, lease_id: str) -> bool:
    """登记当前人工会话并立即聚焦目标；登记与聚焦保持原子顺序。"""
    global _active_focus_lease
    with _focus_session_lock:
        _active_focus_lease = _FocusLease(profile_id=profile_id, lease_id=lease_id)
        return browser_manager.focus_window(profile_id)


def _clear_focus_lease() -> None:
    global _active_focus_lease
    with _focus_session_lock:
        _active_focus_lease = None


def _focus_lease_is_current(profile_id: int, lease_id: str) -> bool:
    lease = _active_focus_lease
    return lease is not None and lease.profile_id == profile_id and lease.lease_id == lease_id


async def _keep_target_window_focused(profile_id: int, lease_id: str) -> None:
    """远程桌面连接存活期间保护目标窗口焦点，失去租约后立即退出。"""
    last_error_log_at = 0.0
    while _focus_lease_is_current(profile_id, lease_id):
        try:
            await asyncio.to_thread(
                browser_manager.focus_window,
                profile_id,
                only_if_needed=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            now = asyncio.get_running_loop().time()
            if now - last_error_log_at >= 10:
                logger.warning(
                    "noVNC 目标窗口焦点保护异常 (profile_id=%s): %s",
                    profile_id,
                    exc,
                )
                last_error_log_at = now
        await asyncio.sleep(VNC_FOCUS_REFRESH_SECONDS)


@router.get("/status")
async def get_vnc_status():
    """查询远程桌面 (noVNC) 是否可用。"""
    if config.DESKTOP:
        return {"available": True, "mode": "cdp", "reason": ""}
    available, reason = await check_vnc_available()
    return {"available": available, "mode": "docker", "reason": reason}


@router.post("/session")
async def create_vnc_session(
    payload: VncSessionRequest | None = None,
    db: Session = Depends(get_db),
):
    """桌面端签发一次性 CDP 画面令牌；Docker 端继续签发 noVNC 链接。"""
    if config.DESKTOP:
        target_profile_id = _resolve_desktop_profile_id(payload)
        viewer_id = uuid.uuid4().hex
        expires_at = time.time() + BROWSER_CDP_TOKEN_TTL_MINUTES * 60
        viewer_hub.create_grant(
            session_id=viewer_id,
            profile_id=target_profile_id,
            expires_at=expires_at,
        )
        stream_token = create_browser_cdp_token(
            BROWSER_CDP_TOKEN_TTL_MINUTES,
            profile_id=target_profile_id,
            viewer_id=viewer_id,
        )
        return {
            "available": True,
            "mode": "cdp",
            "viewer_url": "",
            "stream_url": "/api/v1/ws/browser-cdp",
            "stream_token": stream_token,
            "session_id": viewer_id,
            "protocol_version": BROWSER_CDP_PROTOCOL_VERSION,
            "expires_in": BROWSER_CDP_TOKEN_TTL_MINUTES * 60,
            "focused": False,
            "profile_id": target_profile_id,
        }

    if not config.DESKTOP:
        available, reason = await check_vnc_available()
        if not available:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=reason,
            )

    target_profile_id = _resolve_target_profile_id(db, payload)
    focused = False
    focus_lease_id: str | None = None
    if target_profile_id is not None:
        focus_lease_id = uuid.uuid4().hex
        focused = await asyncio.to_thread(
            _activate_focus_lease,
            target_profile_id,
            focus_lease_id,
        )
    else:
        # 明确打开未绑定账号的通用桌面时，停止旧目标会话继续保护焦点。
        await asyncio.to_thread(_clear_focus_lease)

    vnc_token = create_vnc_token(
        VNC_SESSION_TTL_MINUTES,
        profile_id=target_profile_id,
        focus_lease_id=focus_lease_id,
    )
    ws_path = f"api/v1/ws/vnc?token={vnc_token}"
    encoded_path = quote(ws_path, safe="")
    viewer_url = (
        "/api/v1/novnc/vnc.html"
        f"#autoconnect=1&resize=scale&reconnect=1&reconnect_delay=1500&path={encoded_path}"
    )
    return {
        "available": True,
        "mode": "docker",
        "viewer_url": viewer_url,
        "expires_in": VNC_SESSION_TTL_MINUTES * 60,
        "focused": focused,
        "profile_id": target_profile_id,
    }


def _browser_cdp_subprotocol_and_token(ws: WebSocket) -> tuple[bool, str]:
    protocols = [
        item.strip()
        for item in ws.headers.get("sec-websocket-protocol", "").split(",")
        if item.strip()
    ]
    if BROWSER_CDP_SUBPROTOCOL not in protocols:
        return False, ""
    for protocol in protocols:
        if protocol.startswith(BROWSER_CDP_AUTH_PREFIX):
            return True, protocol[len(BROWSER_CDP_AUTH_PREFIX) :]
    return False, ""


@ws_router.websocket("/ws/browser-cdp")
async def browser_cdp_websocket(ws: WebSocket):
    """桌面端专用画面与输入通道；Docker 模式永远拒绝。"""
    protocol_ok, token = _browser_cdp_subprotocol_and_token(ws)
    if not config.DESKTOP:
        await ws.close(code=4003, reason="Desktop viewer only")
        return
    if not protocol_ok:
        await ws.close(code=4001, reason="Missing viewer protocol")
        return
    if not _is_allowed_ws_origin(ws.headers.get("origin", "")):
        await ws.close(code=4003, reason="Origin not allowed")
        return

    payload = decode_browser_cdp_token(token) if token else None
    if payload is None:
        await ws.close(code=4001, reason="Invalid viewer token")
        return

    profile_id = payload["profile_id"]
    viewer_id = payload["viewer_id"]
    if not viewer_hub.claim(viewer_id, profile_id):
        await ws.close(code=4001, reason="Viewer token expired or already used")
        return
    if not browser_manager.is_running(profile_id):
        viewer_hub.release(viewer_id)
        await ws.close(code=4004, reason="Browser stopped")
        return

    browser_manager.open_manual_view(profile_id)
    await ws.accept(subprotocol=BROWSER_CDP_SUBPROTOCOL)
    try:
        await serve_browser_view(
            ws,
            session_id=viewer_id,
            profile_id=profile_id,
            viewer_id=viewer_id,
        )
    except WebSocketDisconnect:
        pass
    finally:
        browser_manager.close_manual_view(profile_id)
        viewer_hub.release(viewer_id)


@assets_router.get("/novnc")
@assets_router.get("/novnc/{asset_path:path}")
async def serve_novnc_asset(asset_path: str = "vnc.html"):
    """安全提供 noVNC 前端静态文件（不含用户数据；真实 VNC 连接需经 /ws/vnc 鉴权）。"""
    novnc_dir = _get_novnc_dir().resolve()
    if not novnc_dir.is_dir():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="noVNC 未安装")

    rel = (asset_path or "vnc.html").lstrip("/")
    if not rel:
        rel = "vnc.html"
    target = (novnc_dir / rel).resolve()
    if not target.is_relative_to(novnc_dir) or not target.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="文件不存在")

    media_type = _EXTRA_MIME_TYPES.get(target.suffix.lower())
    if media_type is None:
        media_type, _ = mimetypes.guess_type(str(target))
    return FileResponse(target, media_type=media_type)


@ws_router.websocket("/ws/vnc")
async def vnc_websocket_proxy(ws: WebSocket):
    """受 VNC Token 鉴权的 WebSocket <-> 127.0.0.1:5900 TCP 双向字节流代理。"""
    token = ws.query_params.get("token", "")
    token_payload = decode_vnc_token(token) if token else None
    if token_payload is None:
        await ws.close(code=4001, reason="Invalid VNC token")
        return

    requested_protocols = [
        item.strip()
        for item in ws.headers.get("sec-websocket-protocol", "").split(",")
        if item.strip()
    ]
    subprotocol = (
        "binary"
        if "binary" in requested_protocols
        else (requested_protocols[0] if requested_protocols else None)
    )
    await ws.accept(subprotocol=subprotocol)

    port = _get_vnc_port()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(VNC_HOST, port),
            timeout=3.0,
        )
    except Exception as exc:
        logger.warning("无法连接容器 VNC 服务 (127.0.0.1:%s): %s", port, exc)
        with contextlib.suppress(Exception):
            await ws.close(code=1011, reason="VNC unavailable")
        return

    async def ws_to_tcp() -> None:
        try:
            while True:
                message = await ws.receive()
                msg_type = message.get("type")
                if msg_type == "websocket.disconnect":
                    break
                raw_bytes = message.get("bytes")
                if raw_bytes is None and message.get("text") is not None:
                    raw_bytes = message["text"].encode("utf-8")
                if raw_bytes:
                    writer.write(raw_bytes)
                    await writer.drain()
        except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError):
            pass

    async def tcp_to_ws() -> None:
        try:
            while True:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                await ws.send_bytes(chunk)
        except (WebSocketDisconnect, ConnectionResetError, BrokenPipeError, RuntimeError):
            pass

    tasks = [
        asyncio.create_task(ws_to_tcp()),
        asyncio.create_task(tcp_to_ws()),
    ]
    focus_keeper: asyncio.Task | None = None
    target_profile_id = token_payload.get("profile_id")
    focus_lease_id = token_payload.get("focus_lease_id")
    if (
        isinstance(target_profile_id, int)
        and not isinstance(target_profile_id, bool)
        and isinstance(focus_lease_id, str)
        and focus_lease_id
    ):
        focus_keeper = asyncio.create_task(
            _keep_target_window_focused(target_profile_id, focus_lease_id),
            name=f"accops-vnc-focus-{target_profile_id}",
        )
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    finally:
        if focus_keeper is not None:
            focus_keeper.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await focus_keeper
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        with contextlib.suppress(Exception):
            await ws.close()
