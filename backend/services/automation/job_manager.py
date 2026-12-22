"""服务端自动化任务托管（支持前端刷新不中断 + 断线重连恢复日志与进度）。

任务以独立的 asyncio.Task 在后端运行，与前端 WebSocket 连接生命周期解耦：
- 客户端刷新 / 断线仅注销订阅队列，不会取消正在运行的后台任务；
- 仅在显式调用 cancel（WS cancel 指令或 REST cancel 接口）时触发 CancellationToken；
- 新连接可通过 subscribe 原子获取历史步骤快照 + 后续实时事件流（基于 seq 防重防漏）。
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from services.automation.types import CancellationToken, CancelledError

logger = logging.getLogger(__name__)

JobStatus = Literal["running", "completed", "failed", "cancelled"]

MAX_STORED_STEPS = 500
DEFAULT_RETENTION_SECONDS = 600.0


class JobAlreadyRunningError(RuntimeError):
    """同一账号已有自动化任务正在执行时抛出。"""


def merge_step_event(steps: list[dict[str, Any]], incoming: dict[str, Any]) -> None:
    """按前端一致的语义合并步骤事件，原地更新 steps。"""
    status = incoming.get("status")
    step_num = incoming.get("step")
    if status != "running":
        if step_num is not None:
            for idx in range(len(steps) - 1, -1, -1):
                if steps[idx].get("step") == step_num:
                    steps[idx] = incoming
                    return
        else:
            name = incoming.get("name")
            for idx in range(len(steps) - 1, -1, -1):
                existing = steps[idx]
                if (
                    existing.get("step") is None
                    and existing.get("name") == name
                    and existing.get("status") == "running"
                ):
                    steps[idx] = incoming
                    return
    steps.append(incoming)
    if len(steps) > MAX_STORED_STEPS:
        del steps[: len(steps) - MAX_STORED_STEPS]


@dataclass
class AutomationJob:
    """单个账号的托管自动化任务；实现 async send_json 作为事件汇。"""

    job_id: str
    account_id: int
    action: str
    op_key: str
    cancel_token: CancellationToken = field(default_factory=CancellationToken)
    status: JobStatus = "running"
    steps: list[dict[str, Any]] = field(default_factory=list)
    result: dict[str, Any] | None = None
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    seq: int = 0
    _subscribers: set[asyncio.Queue[tuple[int, dict[str, Any]] | None]] = field(
        default_factory=set,
        repr=False,
    )
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _closed: bool = field(default=False, repr=False)
    _cancel_announced: bool = field(default=False, repr=False)

    @property
    def is_running(self) -> bool:
        return self.status == "running" and not self._closed

    async def send_json(self, payload: dict[str, Any]) -> None:
        """记录事件并广播给所有订阅该任务的 WebSocket 客户端。"""
        if self._closed:
            return
        event = dict(payload)
        msg_type = event.get("type")
        self.seq += 1

        if msg_type == "step":
            merge_step_event(self.steps, event)
        elif msg_type in ("result", "error"):
            self.result = event
            self.finished_at = time.time()
            if msg_type == "error":
                self.status = "failed"
            elif event.get("success"):
                self.status = "completed"
            elif self.cancel_token.is_cancelled:
                self.status = "cancelled"
            else:
                self.status = "failed"

        item = (self.seq, event)
        for sub_queue in list(self._subscribers):
            sub_queue.put_nowait(item)

    def subscribe(self) -> tuple[dict[str, Any], int, asyncio.Queue[tuple[int, dict[str, Any]] | None]]:
        """原子获取当前快照、当前序号及实时事件队列。"""
        sub_queue: asyncio.Queue[tuple[int, dict[str, Any]] | None] = asyncio.Queue()
        snapshot = self.to_snapshot()
        snap_seq = self.seq
        if self.is_running:
            self._subscribers.add(sub_queue)
        else:
            sub_queue.put_nowait(None)
        return snapshot, snap_seq, sub_queue

    def unsubscribe(self, sub_queue: asyncio.Queue[tuple[int, dict[str, Any]] | None]) -> None:
        self._subscribers.discard(sub_queue)

    async def request_cancel(self) -> bool:
        """显式取消任务（幂等）。"""
        if not self.is_running:
            return False
        self.cancel_token.cancel()
        if not self._cancel_announced:
            self._cancel_announced = True
            await self.send_json({
                "type": "step",
                "name": "取消操作",
                "status": "info",
                "message": "正在取消...",
            })
        return True

    async def finish_if_open(self, default_error: str | None = None) -> None:
        """确保任务退出时一定有终态 result，并向所有订阅者广播 EOF。"""
        if self._closed:
            return
        if self.result is None:
            if self.cancel_token.is_cancelled:
                message = "操作已取消"
            elif default_error:
                message = default_error
            else:
                message = "操作已结束"
            await self.send_json({
                "type": "result",
                "success": False,
                "message": message,
                "duration_ms": int((time.time() - self.started_at) * 1000),
            })
        if self.finished_at is None:
            self.finished_at = time.time()
        if self.status == "running":
            self.status = "cancelled" if self.cancel_token.is_cancelled else "failed"
        self._closed = True
        for sub_queue in list(self._subscribers):
            sub_queue.put_nowait(None)
        self._subscribers.clear()

    def to_snapshot(self) -> dict[str, Any]:
        return {
            "job_id": self.job_id,
            "account_id": self.account_id,
            "action": self.action,
            "op_key": self.op_key,
            "status": self.status,
            "steps": [dict(step) for step in self.steps],
            "result": dict(self.result) if self.result is not None else None,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class AutomationJobManager:
    """管理所有账号的后台自动化任务与近期快照。"""

    def __init__(self, retention_seconds: float = DEFAULT_RETENTION_SECONDS):
        self._retention_seconds = retention_seconds
        self._by_account: dict[int, AutomationJob] = {}
        self._by_id: dict[str, AutomationJob] = {}

    def _prune_expired(self) -> None:
        now = time.time()
        expired_ids = [
            job_id
            for job_id, job in self._by_id.items()
            if not job.is_running
            and job.finished_at is not None
            and (now - job.finished_at) > self._retention_seconds
        ]
        for job_id in expired_ids:
            job = self._by_id.pop(job_id, None)
            if job and self._by_account.get(job.account_id) is job:
                self._by_account.pop(job.account_id, None)

    def start_job(
        self,
        *,
        account_id: int,
        action: str,
        op_key: str,
        runner: Callable[[AutomationJob], Awaitable[None]],
    ) -> AutomationJob:
        """为指定账号启动后台任务。"""
        self._prune_expired()
        existing = self._by_account.get(account_id)
        if existing is not None and existing.is_running:
            raise JobAlreadyRunningError(
                f"账号 {account_id} 已有正在执行的任务 ({existing.op_key})，请等待完成或先取消"
            )

        job = AutomationJob(
            job_id=uuid.uuid4().hex,
            account_id=account_id,
            action=action,
            op_key=op_key or action,
        )
        self._by_account[account_id] = job
        self._by_id[job.job_id] = job

        async def _run_wrapper() -> None:
            default_error: str | None = None
            try:
                await runner(job)
            except CancelledError:
                job.cancel_token.cancel()
                default_error = "操作已取消"
            except asyncio.CancelledError:
                job.cancel_token.cancel()
                default_error = "操作已取消"
            except Exception as exc:
                logger.exception(
                    "[job_manager] 后台任务异常 (job=%s, account=%s, action=%s)",
                    job.job_id,
                    account_id,
                    action,
                )
                default_error = f"操作异常: {str(exc)[:200]}"
            finally:
                await job.finish_if_open(default_error=default_error)

        job._task = asyncio.create_task(_run_wrapper(), name=f"accops-job-{account_id}-{action}")
        return job

    def get_job(self, account_id: int, job_id: str | None = None) -> AutomationJob | None:
        self._prune_expired()
        if job_id:
            job = self._by_id.get(job_id)
            if job and job.account_id == account_id:
                return job
        return self._by_account.get(account_id)

    def list_jobs(self) -> list[dict[str, Any]]:
        self._prune_expired()
        jobs = sorted(self._by_account.values(), key=lambda j: j.started_at)
        return [job.to_snapshot() for job in jobs]

    async def cancel(self, account_id: int) -> bool:
        self._prune_expired()
        job = self._by_account.get(account_id)
        if job is None:
            return False
        return await job.request_cancel()

    async def shutdown(self) -> None:
        """应用关闭时取消并回收所有仍在运行的后台任务。"""
        tasks: list[asyncio.Task[Any]] = []
        for job in list(self._by_account.values()):
            if job.is_running:
                job.cancel_token.cancel()
                if job._task and not job._task.done():
                    job._task.cancel()
                    tasks.append(job._task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def clear(self) -> None:
        """测试用：清空任务状态。"""
        self._by_account.clear()
        self._by_id.clear()


automation_job_manager = AutomationJobManager()

__all__ = [
    "AutomationJob",
    "AutomationJobManager",
    "JobAlreadyRunningError",
    "automation_job_manager",
    "merge_step_event",
]
