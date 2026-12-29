"""桌面客户端内的人工验证浏览器：CDP 画面、目标页跟踪与输入转发。

Docker/noVNC 链路不经过本模块。桌面端继续保持真实有头 Chrome，只通过独立
CDP WebSocket 读取画面并把白名单键鼠事件写回同一个目标页。
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import math
import threading
import time
import urllib.request
from dataclasses import dataclass
from typing import Any

from fastapi import WebSocket
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from services.browser import browser_manager
from services.desktop_browser_launcher import ensure_hidden_browser
from services.guide_form import guide_form_lock
from services.page_inspector import (
    PageTabSnapshot,
    sanitize_url_for_display,
    select_primary_tab,
)

logger = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
SCREENCAST_QUALITY = 72
SCREENCAST_MAX_WIDTH = 1600
SCREENCAST_MAX_HEIGHT = 1000
TARGET_REFRESH_SECONDS = 0.4
SCREENSHOT_FALLBACK_AFTER_SECONDS = 1.6
SCREENSHOT_FALLBACK_INTERVAL_SECONDS = 0.75
MAX_CLIENT_MESSAGE_BYTES = 64 * 1024


@dataclass
class _Grant:
    session_id: str
    profile_id: int
    expires_at: float
    consumed: bool = False


class ViewerHub:
    """一次性画面令牌与每个 profile 的单 viewer 租约。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._grants: dict[str, _Grant] = {}
        self._active: dict[int, str] = {}

    def _prune_locked(self, now: float | None = None) -> None:
        current = time.time() if now is None else now
        expired = [
            session_id
            for session_id, grant in self._grants.items()
            if grant.expires_at <= current
        ]
        for session_id in expired:
            grant = self._grants.pop(session_id, None)
            if grant and self._active.get(grant.profile_id) == session_id:
                self._active.pop(grant.profile_id, None)

    def create_grant(self, *, session_id: str, profile_id: int, expires_at: float) -> bool:
        with self._lock:
            self._prune_locked()
            # 新会话签发后，旧但尚未连接的令牌立即失效。
            stale = [
                key
                for key, grant in self._grants.items()
                if grant.profile_id == profile_id and not grant.consumed
            ]
            for key in stale:
                self._grants.pop(key, None)
            self._grants[session_id] = _Grant(session_id, int(profile_id), float(expires_at))
            return True

    def claim(self, session_id: str, profile_id: int) -> bool:
        with self._lock:
            self._prune_locked()
            grant = self._grants.get(session_id)
            if (
                grant is None
                or grant.consumed
                or grant.profile_id != int(profile_id)
                or grant.expires_at <= time.time()
            ):
                return False
            grant.consumed = True
            self._active[int(profile_id)] = session_id
            return True

    def is_current(self, profile_id: int, session_id: str) -> bool:
        with self._lock:
            return self._active.get(int(profile_id)) == session_id

    def release(self, session_id: str) -> None:
        with self._lock:
            grant = self._grants.pop(session_id, None)
            if grant and self._active.get(grant.profile_id) == session_id:
                self._active.pop(grant.profile_id, None)


viewer_hub = ViewerHub()


@dataclass(frozen=True)
class ViewerTarget:
    target_id: str
    url: str
    title: str
    websocket_url: str


def fetch_viewer_target(port: int, *, last_action: str = "") -> ViewerTarget | None:
    """从本地 CDP 列表中选出当前最需要人工处理的目标页。"""
    if not port or port <= 0:
        return None
    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{int(port)}/json/list",
            timeout=0.8,
        ) as response:
            entries = json.loads(response.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        logger.debug("[desktop-cdp] 读取目标页失败 (port=%s): %s", port, exc)
        return None
    if not isinstance(entries, list):
        return None

    by_id: dict[str, dict[str, Any]] = {}
    snapshots: list[PageTabSnapshot] = []
    for entry in entries:
        if not isinstance(entry, dict) or entry.get("type") != "page":
            continue
        target_id = str(entry.get("id") or "").strip()
        ws_url = str(entry.get("webSocketDebuggerUrl") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not target_id or not ws_url.startswith(("ws://127.0.0.1:", "wss://127.0.0.1:")):
            continue
        if url.startswith(("devtools://", "chrome-extension://")):
            continue
        by_id[target_id] = entry
        snapshots.append(
            PageTabSnapshot(
                tab_id=target_id,
                url=url,
                title=str(entry.get("title") or "").strip(),
            )
        )
    selected = select_primary_tab(snapshots, last_action=last_action)
    if selected is None:
        return None
    entry = by_id[selected.tab_id]
    return ViewerTarget(
        target_id=selected.tab_id,
        url=sanitize_url_for_display(selected.url),
        title=selected.title,
        websocket_url=str(entry["webSocketDebuggerUrl"]),
    )


def encode_frame(
    *,
    seq: int,
    target_id: str,
    input_width: int,
    input_height: int,
    metadata: dict[str, Any] | None,
    jpeg: bytes,
) -> bytes:
    """编码二进制帧：4 字节大端头长度 + UTF-8 JSON + JPEG。"""
    header = json.dumps(
        {
            "v": PROTOCOL_VERSION,
            "type": "frame",
            "seq": int(seq),
            "target_id": target_id,
            "input_width": int(input_width),
            "input_height": int(input_height),
            "metadata": metadata or {},
        },
        separators=(",", ":"),
    ).encode("utf-8")
    return len(header).to_bytes(4, "big") + header + jpeg


def _finite_number(value: Any, *, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} 不是数字")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError(f"{field} 不是有限数字")
    return number


def _bounded_int(value: Any, *, field: str, low: int, high: int, default: int | None = None) -> int:
    if value is None and default is not None:
        return default
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise ValueError(f"{field} 超出范围")
    return value


def _normalized_point(message: dict[str, Any]) -> tuple[float, float]:
    x = _finite_number(message.get("x"), field="x")
    y = _finite_number(message.get("y"), field="y")
    if not 0.0 <= x <= 1.0 or not 0.0 <= y <= 1.0:
        raise ValueError("归一化坐标超出范围")
    return x, y


class _InputTracker:
    """记录当前按下的键/鼠标按钮，供切换目标、断线和 release_all 配对释放。"""

    def __init__(self) -> None:
        self.keys: dict[str, tuple[int, int, int, str]] = {}
        self.mouse_buttons: set[str] = set()
        self.last_point = (0.0, 0.0)

    def clear(self) -> None:
        self.keys.clear()
        self.mouse_buttons.clear()


class CdpConnection:
    def __init__(
        self,
        websocket_url: str,
        *,
        on_frame: Any,
    ) -> None:
        self.websocket_url = websocket_url
        self.on_frame = on_frame
        self._ws = None
        self._next_id = 0
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._send_lock = asyncio.Lock()
        self._closed = asyncio.Event()
        self._read_task: asyncio.Task | None = None

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    async def open(self) -> None:
        self._ws = await connect(
            self.websocket_url,
            max_size=20 * 1024 * 1024,
            open_timeout=5,
            ping_interval=20,
            ping_timeout=20,
        )
        self._read_task = asyncio.create_task(
            self._read_loop(),
            name="accops-desktop-cdp-reader",
        )

    async def _send_no_wait(self, method: str, params: dict[str, Any] | None = None) -> None:
        if self._ws is None or self.closed:
            return
        self._next_id += 1
        message = {"id": self._next_id, "method": method, "params": params or {}}
        async with self._send_lock:
            await self._ws.send(json.dumps(message, separators=(",", ":")))

    async def command(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = 5.0,
    ) -> dict[str, Any]:
        if self._ws is None or self.closed:
            raise RuntimeError("CDP 连接已关闭")
        loop = asyncio.get_running_loop()
        self._next_id += 1
        command_id = self._next_id
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[command_id] = future
        message = {"id": command_id, "method": method, "params": params or {}}
        try:
            async with self._send_lock:
                await self._ws.send(json.dumps(message, separators=(",", ":")))
            result = await asyncio.wait_for(future, timeout=timeout)
            if result.get("error"):
                raise RuntimeError(f"CDP {method} 失败: {result['error']}")
            return result.get("result") or {}
        finally:
            self._pending.pop(command_id, None)

    async def _read_loop(self) -> None:
        try:
            assert self._ws is not None
            async for raw in self._ws:
                message = json.loads(raw)
                message_id = message.get("id")
                if isinstance(message_id, int):
                    future = self._pending.get(message_id)
                    if future is not None and not future.done():
                        future.set_result(message)
                    continue
                if message.get("method") == "Page.screencastFrame":
                    params = message.get("params") or {}
                    frame_session = params.get("sessionId")
                    if isinstance(frame_session, int):
                        with contextlib.suppress(Exception):
                            await self._send_no_wait(
                                "Page.screencastFrameAck",
                                {"sessionId": frame_session},
                            )
                    data = params.get("data")
                    metadata = params.get("metadata")
                    if isinstance(data, str) and isinstance(metadata, dict):
                        try:
                            jpeg = base64.b64decode(data, validate=True)
                            self.on_frame(jpeg, metadata)
                        except Exception as exc:
                            logger.debug("[desktop-cdp] 解码 screencastFrame 失败: %s", exc)
        except (ConnectionClosed, OSError, asyncio.CancelledError):
            pass
        except Exception as exc:
            logger.debug("[desktop-cdp] 页面 CDP 读取循环结束: %s", exc)
        finally:
            self._closed.set()
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(RuntimeError("CDP 连接已断开"))
            self._pending.clear()

    async def close(self) -> None:
        if self._ws is not None and not self.closed:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    self.command("Page.stopScreencast", timeout=1.0),
                    timeout=1.2,
                )
        if self._ws is not None:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._read_task is not None:
            self._read_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._read_task
        self._closed.set()


class DesktopCdpViewerSession:
    def __init__(self, websocket: WebSocket, *, session_id: str, profile_id: int, viewer_id: str):
        self.websocket = websocket
        self.session_id = session_id
        self.profile_id = profile_id
        self.viewer_id = viewer_id
        self._stop = asyncio.Event()
        self._frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)
        self._connection: CdpConnection | None = None
        self._connection_generation = 0
        self._target: ViewerTarget | None = None
        self._seq = 0
        self._input_width = 1280
        self._input_height = 800
        self._last_frame_at = 0.0
        self._last_capture_at = 0.0
        self._tracker = _InputTracker()
        self._input_lock = asyncio.Lock()

    def _push_frame(self, jpeg: bytes, metadata: dict[str, Any] | None, target: ViewerTarget) -> None:
        if not jpeg.startswith(b"\xff\xd8"):
            return
        metadata = metadata or {}
        device_width = metadata.get("deviceWidth")
        device_height = metadata.get("deviceHeight")
        if (
            isinstance(device_width, (int, float))
            and isinstance(device_height, (int, float))
            and 320 <= device_width <= 8192
            and 240 <= device_height <= 8192
        ):
            self._input_width = max(1, int(round(device_width)))
            self._input_height = max(1, int(round(device_height)))
        self._seq += 1
        packet = encode_frame(
            seq=self._seq,
            target_id=target.target_id,
            input_width=self._input_width,
            input_height=self._input_height,
            metadata=metadata,
            jpeg=jpeg,
        )
        if self._frames.full():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._frames.get_nowait()
        with contextlib.suppress(asyncio.QueueFull):
            self._frames.put_nowait(packet)
        self._last_frame_at = time.monotonic()

    async def _send_control(self, payload: dict[str, Any]) -> None:
        await self.websocket.send_json(payload)

    async def _refresh_layout_metrics(self, connection: CdpConnection) -> None:
        result = await connection.command("Page.getLayoutMetrics")
        viewport = result.get("cssVisualViewport") or result.get("visualViewport") or {}
        width = viewport.get("clientWidth")
        height = viewport.get("clientHeight")
        if (
            isinstance(width, (int, float))
            and isinstance(height, (int, float))
            and width >= 1
            and height >= 1
        ):
            self._input_width = max(1, int(round(width)))
            self._input_height = max(1, int(round(height)))

    async def _capture_once(self, connection: CdpConnection) -> None:
        target = self._target
        if target is None or connection.closed:
            return
        await self._refresh_layout_metrics(connection)
        result = await connection.command(
            "Page.captureScreenshot",
            {
                "format": "jpeg",
                "quality": 68,
                "fromSurface": True,
                "captureBeyondViewport": False,
            },
            timeout=3.0,
        )
        data = result.get("data")
        if not isinstance(data, str):
            return
        jpeg = base64.b64decode(data, validate=True)
        metadata = {
            "deviceWidth": self._input_width,
            "deviceHeight": self._input_height,
            "pageScaleFactor": 1,
        }
        self._push_frame(jpeg, metadata, target)
        self._last_capture_at = time.monotonic()

    async def _close_connection(self) -> None:
        connection = self._connection
        self._connection = None
        if connection is not None:
            await self._release_all(connection)
            await connection.close()

    async def _connect_target(self, target: ViewerTarget, *, initial: bool) -> None:
        await self._close_connection()
        self._tracker.clear()
        while not self._frames.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                self._frames.get_nowait()
        self._connection_generation += 1
        generation = self._connection_generation
        self._target = target

        def on_frame(jpeg: bytes, metadata: dict[str, Any]) -> None:
            if generation != self._connection_generation or self._target != target:
                return
            self._push_frame(jpeg, metadata, target)

        connection = CdpConnection(target.websocket_url, on_frame=on_frame)
        await connection.open()
        self._connection = connection
        await connection.command("Page.enable")
        await self._refresh_layout_metrics(connection)
        await connection.command(
            "Page.startScreencast",
            {
                "format": "jpeg",
                "quality": SCREENCAST_QUALITY,
                "maxWidth": SCREENCAST_MAX_WIDTH,
                "maxHeight": SCREENCAST_MAX_HEIGHT,
                "everyNthFrame": 1,
            },
        )
        control = {
            "type": "ready" if initial else "target_changed",
            "clear": not initial,
            "session_id": self.session_id,
            "target_id": target.target_id,
            "url": target.url,
            "title": target.title,
            "input_width": self._input_width,
            "input_height": self._input_height,
        }
        await self._send_control(control)
        self._last_frame_at = time.monotonic()
        await self._capture_once(connection)

    async def _retarget_loop(self) -> None:
        first = True
        last_hide_check_at = 0.0
        while not self._stop.is_set():
            if not viewer_hub.is_current(self.profile_id, self.viewer_id):
                with contextlib.suppress(Exception):
                    await self.websocket.close(code=4009, reason="Viewer taken over")
                return
            if not browser_manager.is_running(self.profile_id):
                with contextlib.suppress(Exception):
                    await self.websocket.close(code=4004, reason="Browser stopped")
                return
            browser_manager.touch_activity(self.profile_id)
            instance = browser_manager.get_instance(self.profile_id)
            if instance is None or not instance.port:
                await asyncio.sleep(TARGET_REFRESH_SECONDS)
                continue
            # 隐藏状态可能在 Chrome 新开标签页或系统激活应用后被 macOS 恢复，
            # 人工画面存在期间持续复核，确保始终不弹出独立浏览器窗口。
            hide_now = time.monotonic()
            if getattr(instance, "data_dir", "") and hide_now - last_hide_check_at >= 2.0:
                last_hide_check_at = hide_now
                await asyncio.to_thread(ensure_hidden_browser, instance.data_dir)
            target = await asyncio.to_thread(
                fetch_viewer_target,
                instance.port,
                last_action=getattr(instance, "last_action", ""),
            )
            if target is None:
                await self._close_connection()
                self._target = None
                await asyncio.sleep(TARGET_REFRESH_SECONDS)
                continue
            connection = self._connection
            needs_connect = (
                self._target is None
                or target.target_id != self._target.target_id
                or connection is None
                or connection.closed
            )
            if needs_connect:
                try:
                    await self._connect_target(target, initial=first)
                    first = False
                except Exception as exc:
                    logger.warning(
                        "[desktop-cdp] 连接目标页失败 (profile_id=%s, target=%s): %s",
                        self.profile_id,
                        target.target_id,
                        exc,
                    )
                    await self._close_connection()
                    self._target = None
                    await asyncio.sleep(0.6)
                    continue
            else:
                now = time.monotonic()
                connection = self._connection
                if (
                    connection is not None
                    and not connection.closed
                    and now - self._last_frame_at >= SCREENSHOT_FALLBACK_AFTER_SECONDS
                    and now - self._last_capture_at
                    >= SCREENSHOT_FALLBACK_INTERVAL_SECONDS
                ):
                    try:
                        await self._capture_once(connection)
                    except Exception as exc:
                        logger.debug("[desktop-cdp] 截图兜底失败: %s", exc)
            await asyncio.sleep(TARGET_REFRESH_SECONDS)

    async def _send_loop(self) -> None:
        while not self._stop.is_set():
            packet = await self._frames.get()
            await self.websocket.send_bytes(packet)

    async def _release_all(self, connection: CdpConnection | None = None) -> None:
        connection = connection or self._connection
        if connection is None or connection.closed:
            self._tracker.clear()
            return
        async with self._input_lock:
            for code, (key, virtual_key, modifiers, key_payload) in list(self._tracker.keys.items()):
                with contextlib.suppress(Exception):
                    await connection.command(
                        "Input.dispatchKeyEvent",
                        {
                            "type": "keyUp",
                            "key": key_payload,
                            "code": code,
                            "windowsVirtualKeyCode": virtual_key,
                            "modifiers": modifiers,
                        },
                        timeout=1.0,
                    )
            for button in list(self._tracker.mouse_buttons):
                with contextlib.suppress(Exception):
                    await connection.command(
                        "Input.dispatchMouseEvent",
                        {
                            "type": "mouseReleased",
                            "x": self._tracker.last_point[0],
                            "y": self._tracker.last_point[1],
                            "button": button,
                            "buttons": 0,
                            "clickCount": 1,
                        },
                        timeout=1.0,
                    )
            self._tracker.clear()

    def _map_point(self, message: dict[str, Any]) -> tuple[float, float]:
        x, y = _normalized_point(message)
        px = max(0.0, min(float(self._input_width - 1), x * max(0, self._input_width - 1)))
        py = max(0.0, min(float(self._input_height - 1), y * max(0, self._input_height - 1)))
        self._tracker.last_point = (px, py)
        return px, py

    async def _dispatch_input(self, message: dict[str, Any]) -> None:
        if not viewer_hub.is_current(self.profile_id, self.viewer_id):
            return
        connection = self._connection
        if connection is None or connection.closed:
            return
        kind = str(message.get("type") or "")
        if kind == "release_all":
            await self._release_all(connection)
            await self._send_control({"type": "released"})
            return
        modifiers = _bounded_int(
            message.get("modifiers"),
            field="modifiers",
            low=0,
            high=15,
            default=0,
        )
        async with self._input_lock:
            if kind == "pointer":
                action = str(message.get("action") or "")
                if action not in ("move", "down", "up"):
                    raise ValueError("pointer action 无效")
                x, y = self._map_point(message)
                button = str(message.get("button") or "none")
                if button not in ("none", "left", "middle", "right"):
                    raise ValueError("pointer button 无效")
                if action == "move":
                    cdp_type = "mouseMoved"
                elif action == "down":
                    if button == "none":
                        raise ValueError("pointer down 缺少 button")
                    cdp_type = "mousePressed"
                    self._tracker.mouse_buttons.add(button)
                else:
                    if button == "none":
                        raise ValueError("pointer up 缺少 button")
                    cdp_type = "mouseReleased"
                    self._tracker.mouse_buttons.discard(button)
                buttons = _bounded_int(
                    message.get("buttons"),
                    field="buttons",
                    low=0,
                    high=31,
                    default=0,
                )
                click_count = _bounded_int(
                    message.get("click_count"),
                    field="click_count",
                    low=1,
                    high=3,
                    default=1,
                )
                params: dict[str, Any] = {
                    "type": cdp_type,
                    "x": x,
                    "y": y,
                    "button": button,
                    "buttons": buttons,
                    "clickCount": click_count,
                    "modifiers": modifiers,
                }
                await connection.command("Input.dispatchMouseEvent", params)
                return

            if kind == "wheel":
                x, y = self._map_point(message)
                delta_x = _finite_number(message.get("delta_x", 0), field="delta_x")
                delta_y = _finite_number(message.get("delta_y", 0), field="delta_y")
                if abs(delta_x) > 10000 or abs(delta_y) > 10000:
                    raise ValueError("滚轮增量超出范围")
                await connection.command(
                    "Input.dispatchMouseEvent",
                    {
                        "type": "mouseWheel",
                        "x": x,
                        "y": y,
                        "deltaX": delta_x,
                        "deltaY": delta_y,
                        "modifiers": modifiers,
                    },
                )
                return

            if kind == "key":
                action = str(message.get("action") or "")
                if action not in ("down", "up"):
                    raise ValueError("key action 无效")
                key = str(message.get("key") or "")[:64]
                code = str(message.get("code") or "")[:64]
                text = str(message.get("text") or "")[:4096]
                virtual_key = _bounded_int(
                    message.get("virtual_key"),
                    field="virtual_key",
                    low=0,
                    high=255,
                    default=0,
                )
                repeat = bool(message.get("repeat"))
                if action == "down":
                    self._tracker.keys[code or key] = (code, virtual_key, modifiers, key)
                    event: dict[str, Any] = {
                        "type": "keyDown" if text else "rawKeyDown",
                        "key": key,
                        "code": code,
                        "windowsVirtualKeyCode": virtual_key,
                        "modifiers": modifiers,
                        "autoRepeat": repeat,
                    }
                    if text:
                        event["text"] = text
                        event["unmodifiedText"] = text
                else:
                    self._tracker.keys.pop(code or key, None)
                    event = {
                        "type": "keyUp",
                        "key": key,
                        "code": code,
                        "windowsVirtualKeyCode": virtual_key,
                        "modifiers": modifiers,
                    }
                await connection.command("Input.dispatchKeyEvent", event)
                return

            if kind == "text":
                text = str(message.get("text") or "")[:4096]
                if text:
                    await connection.command("Input.insertText", {"text": text})
                return

            if kind == "ime":
                action = str(message.get("action") or "")
                text = str(message.get("text") or "")[:4096]
                selection_start = _bounded_int(
                    message.get("selection_start"),
                    field="selection_start",
                    low=0,
                    high=4096,
                    default=len(text),
                )
                selection_end = _bounded_int(
                    message.get("selection_end"),
                    field="selection_end",
                    low=0,
                    high=4096,
                    default=len(text),
                )
                if action == "cancel":
                    await connection.command(
                        "Input.imeSetComposition",
                        {"text": "", "selectionStart": 0, "selectionEnd": 0},
                    )
                elif action == "commit":
                    if text:
                        await connection.command("Input.insertText", {"text": text})
                elif action == "set":
                    await connection.command(
                        "Input.imeSetComposition",
                        {
                            "text": text,
                            "selectionStart": min(selection_start, len(text)),
                            "selectionEnd": min(selection_end, len(text)),
                        },
                    )
                else:
                    raise ValueError("ime action 无效")
                return

            raise ValueError("未知输入消息")

    async def _input_loop(self) -> None:
        while not self._stop.is_set():
            message = await self.websocket.receive()
            if message.get("type") == "websocket.disconnect":
                return
            raw = message.get("text")
            if raw is None:
                continue
            if len(raw.encode("utf-8")) > MAX_CLIENT_MESSAGE_BYTES:
                await self._send_control({"type": "error", "message": "输入消息超过大小限制"})
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                await self._send_control({"type": "error", "message": "输入消息不是有效 JSON"})
                continue
            if not isinstance(payload, dict):
                await self._send_control({"type": "error", "message": "输入消息必须是 JSON 对象"})
                continue
            profile_lock = guide_form_lock(self.profile_id)
            while not profile_lock.acquire(blocking=False):
                await asyncio.sleep(0.02)
            try:
                await self._dispatch_input(payload)
            except ValueError as exc:
                await self._send_control({"type": "error", "message": str(exc)})
            except Exception as exc:
                logger.debug("[desktop-cdp] 输入转发失败: %s", exc)
            finally:
                profile_lock.release()

    async def run(self) -> None:
        tasks = [
            asyncio.create_task(self._retarget_loop(), name="accops-desktop-cdp-target"),
            asyncio.create_task(self._send_loop(), name="accops-desktop-cdp-send"),
            asyncio.create_task(self._input_loop(), name="accops-desktop-cdp-input"),
        ]
        try:
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self._stop.set()
            await self._close_connection()
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


async def serve_browser_view(
    websocket: WebSocket,
    *,
    session_id: str,
    profile_id: int,
    viewer_id: str,
) -> None:
    """运行一个已经完成鉴权并 accept 的桌面 CDP viewer 会话。"""
    session = DesktopCdpViewerSession(
        websocket,
        session_id=session_id,
        profile_id=profile_id,
        viewer_id=viewer_id,
    )
    await session.run()
