"""自动化 WebSocket 基础设施 (步骤回调 / 队列转发 / 取消轮询 / 任务结果)。

公开 API: create_step_handler / drain_task_queue / get_task_result / flush_step_messages。
内部细节: _poll_cancel_command / _sanitize_error。
"""
from __future__ import annotations

import asyncio
import json
import logging
import queue
import re
import time

from fastapi import WebSocket, WebSocketDisconnect

from services.automation.types import CancellationToken

logger = logging.getLogger(__name__)
DEFAULT_CANCEL_GRACE_SECONDS = 3.0


def _consume_task_exception(done_task) -> None:
    """安全消费已完成/已取消任务的异常，避免 asyncio 输出 Task exception was never retrieved。"""
    try:
        if done_task.done() and not done_task.cancelled():
            done_task.exception()
    except Exception:
        pass


def create_step_handler(msg_queue: queue.Queue, step_offset: int = 0):
    """创建带步骤偏移的步骤回调。"""
    def on_step(step_data: dict):
        if step_offset and step_data.get("step"):
            step_data = {**step_data, "step": step_data["step"] + step_offset}
        msg_queue.put(step_data)

    return on_step


async def flush_step_messages(sink, msg_queue: queue.Queue):
    """将队列中的步骤消息转发给前端。"""
    # queue.empty() 与 get_nowait() 之间存在竞态; 以 try/except 收口防御 queue.Empty
    while True:
        try:
            message = msg_queue.get_nowait()
        except queue.Empty:
            break
        if message.get("type") != "result":
            await sink.send_json(message)


async def _poll_cancel_command(ws: WebSocket, cancel_token: CancellationToken) -> bool:
    """轮询前端取消命令; 返回 False 表示连接已断开。"""
    try:
        raw_cancel = await asyncio.wait_for(ws.receive_text(), timeout=0.1)
        incoming = json.loads(raw_cancel)
        # 客户端可能发送非 dict JSON (如纯数字/字符串), 忽略而非崩溃
        if isinstance(incoming, dict) and incoming.get("action") == "cancel":
            cancel_token.cancel()
            await ws.send_json({"type": "step", "name": "取消操作", "status": "info", "message": "正在取消..."})
        return True
    except TimeoutError:
        return True
    except json.JSONDecodeError:
        return True
    except WebSocketDisconnect:
        cancel_token.cancel()
        return False
    except RuntimeError:
        # WebSocket 处于无法 receive 的状态 (已关闭/状态错乱), 视为断连
        cancel_token.cancel()
        return False


async def drain_task_queue(
    sink,
    msg_queue: queue.Queue,
    task,
    cancel_token: CancellationToken,
    *,
    cancel_grace_seconds: float | None = None,
) -> bool:
    """在任务执行期间持续转发步骤到 sink (AutomationJob 或 WebSocket)。

    当 sink 是托管任务（非直接 WebSocket）时，不再绑定连接生命周期，
    仅在显式触发 cancel_token 时返回 False。
    一旦触发取消，最多等待 cancel_grace_seconds 宽限期让底层线程收尾；
    超时仍未结束则主动 cancel task 并立即返回 False，确保槽位与 UI 及时收口。
    """
    is_raw_ws = isinstance(sink, WebSocket)
    grace_seconds = (
        DEFAULT_CANCEL_GRACE_SECONDS
        if cancel_grace_seconds is None
        else float(cancel_grace_seconds)
    )
    cancel_deadline: float | None = None
    while not task.done():
        await flush_step_messages(sink, msg_queue)
        if cancel_token.is_cancelled:
            if cancel_deadline is None:
                cancel_deadline = time.monotonic() + max(0.0, grace_seconds)
            elif time.monotonic() >= cancel_deadline:
                logger.warning(
                    "[ws_helpers] 取消宽限期 (%.1fs) 已到，底层任务仍未退出，强制收口",
                    grace_seconds,
                )
                if not task.done():
                    task.cancel()
                    if hasattr(task, "add_done_callback"):
                        task.add_done_callback(_consume_task_exception)
                await flush_step_messages(sink, msg_queue)
                return False
        if is_raw_ws:
            if not await _poll_cancel_command(sink, cancel_token):
                if not task.done():
                    task.cancel()
                    if hasattr(task, "add_done_callback"):
                        task.add_done_callback(_consume_task_exception)
                return False
        else:
            await asyncio.sleep(0.05)

    await flush_step_messages(sink, msg_queue)
    if cancel_token.is_cancelled:
        _consume_task_exception(task)
        return False
    return True


def _sanitize_error(exc: Exception) -> str:
    """Truncate and strip internal file paths from exception messages."""
    msg = str(exc)[:200]
    msg = re.sub(r'/[\w/.-]+\.py:\d+', '[internal]', msg)
    return msg


def get_task_result(task):
    """提取已完成任务的结果与错误消息。"""
    if task.cancelled():
        return None, "操作已取消"
    if not task.done():
        return None, "操作未完成"
    exception = task.exception()
    if exception:
        return None, _sanitize_error(exception)
    return task.result(), ""


__all__ = [
    "DEFAULT_CANCEL_GRACE_SECONDS",
    "create_step_handler",
    "drain_task_queue",
    "flush_step_messages",
    "get_task_result",
]
