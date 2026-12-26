"""单次 / 批量修改 Google 账号密码的后台任务托管。

特性：
- 支持单账号与多账号并行执行（默认不限并发，也可在系统设置中填写正整数按需限流）
- 浏览器未启动时自动创建/复用配置并拉起，完成后按策略自动关闭新启动的浏览器
  （原本已运行的浏览器保持不变；遇到人机/人工验证时保留浏览器便于 noVNC 接管）
  （批次运行中可对单个失败/取消账号就地重新排队，不中断其他账号的并行进度）
- 每个账号同步接入 AutomationJobManager，因此仪表盘、任务列表和页面刷新恢复均保持一致
- 仅在 Google 明确确认改密成功后，才落库新密码并刷新 Cookies；失败绝不覆盖原密码
"""
from __future__ import annotations

import asyncio
import logging
import queue
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from core.constants import ACTION_CHANGE_PASSWORD
from models.database import get_db_session
from models.orm import Account
from services.account import update_account_fields
from services.account_abandoned import disable_manual_handoff, mark_account_abandoned
from services.automation.browser_profiles import ensure_account_browser_profile
from services.automation.job_manager import (
    AutomationJob,
    JobAlreadyRunningError,
    automation_job_manager,
    merge_step_event,
)
from services.automation.persistence import decrypt_field, save_browser_cookies
from services.automation.runners import run_change_password
from services.automation.types import CancellationToken, CancelledError, ErrorCode
from services.automation.ws_helpers import (
    create_step_handler,
    drain_task_queue,
    get_task_result,
)
from services.browser import browser_manager
from services.password_generator import (
    PASSWORD_DEFAULT_LENGTH,
    generate_random_password,
    resolve_target_password,
    validate_new_password,
    validate_password_length,
)

logger = logging.getLogger(__name__)

PasswordChangeMode = Literal["random_each", "random_shared", "custom"]
BatchStatus = Literal["running", "completed", "partial", "failed", "cancelled"]
ItemStatus = Literal["pending", "running", "success", "failed", "cancelled", "skipped"]

BATCH_RETENTION_SECONDS = 1800.0


class PasswordBatchNotFoundError(LookupError):
    """原改密批次不存在或已过期。"""


class PasswordBatchConflictError(RuntimeError):
    """原改密批次或目标账号当前正在执行任务，暂不可重试。"""


class _DualEventSink:
    """同时把步骤事件推送给 AutomationJob 和批量改密单项快照。"""

    def __init__(self, job: AutomationJob, item: PasswordBatchItem):
        self._job = job
        self._item = item

    async def send_json(self, payload: dict[str, Any]) -> None:
        if payload.get("type") == "step":
            merge_step_event(self._item.steps, dict(payload))
        await self._job.send_json(payload)


@dataclass
class PasswordBatchItem:
    account_id: int
    email: str
    status: ItemStatus = "pending"
    new_password: str = ""
    password_length: int = 0
    message: str = ""
    error_code: str = ""
    needs_manual: bool = False
    current_url: str = ""
    profile_id: int | None = None
    steps: list[dict[str, Any]] = field(default_factory=list)
    started_at: float | None = None
    finished_at: float | None = None
    duration_ms: int = 0
    _auto_launched: bool = field(default=False, repr=False)

    def to_dict(self) -> dict[str, Any]:
        running_browser = bool(
            self.profile_id is not None and browser_manager.is_running(self.profile_id)
        )
        return {
            "account_id": self.account_id,
            "email": self.email,
            "status": self.status,
            "new_password": self.new_password,
            "password_length": self.password_length,
            "message": self.message,
            "error_code": self.error_code or None,
            "needs_manual": self.needs_manual,
            "current_url": self.current_url,
            "profile_id": self.profile_id,
            "browser_running": running_browser,
            "steps": [dict(s) for s in self.steps],
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
        }


@dataclass
class PasswordBatchJob:
    batch_id: str
    mode: PasswordChangeMode
    password_length: int
    shared_password: str
    auto_close_browser: bool
    items: list[PasswordBatchItem]
    status: BatchStatus = "running"
    cancel_token: CancellationToken = field(default_factory=CancellationToken)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    _active_jobs: dict[int, AutomationJob] = field(default_factory=dict, repr=False)
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)
    _item_tasks: dict[int, asyncio.Task[Any]] = field(default_factory=dict, repr=False)
    _semaphore: asyncio.Semaphore | None = field(default=None, repr=False)
    _loop: asyncio.AbstractEventLoop | None = field(default=None, repr=False)

    @property
    def is_running(self) -> bool:
        return self.status == "running"

    async def request_cancel(self) -> bool:
        if not self.is_running:
            return False
        self.cancel_token.cancel()
        for item in self.items:
            if item.status == "pending":
                item.status = "cancelled"
                item.error_code = ErrorCode.CANCELLED.value
                item.message = "批量任务已取消"
                if item.finished_at is None:
                    item.finished_at = time.time()
        # 仍在信号量队列里排队的项直接取消任务；已开始执行的任务走 cancel_token 协作取消
        for aid, task in list(self._item_tasks.items()):
            if task.done():
                continue
            item = next((i for i in self.items if i.account_id == aid), None)
            if item is not None and item.status == "cancelled":
                task.cancel()
        for job in list(self._active_jobs.values()):
            if job.is_running:
                await job.request_cancel()
        return True

    def to_snapshot(self) -> dict[str, Any]:
        total = len(self.items)
        success_count = sum(1 for item in self.items if item.status == "success")
        failed_count = sum(1 for item in self.items if item.status == "failed")
        cancelled_count = sum(1 for item in self.items if item.status == "cancelled")
        skipped_count = sum(1 for item in self.items if item.status == "skipped")
        running_count = sum(1 for item in self.items if item.status == "running")
        pending_count = sum(1 for item in self.items if item.status == "pending")
        completed_count = success_count + failed_count + cancelled_count + skipped_count
        running_ids = [item.account_id for item in self.items if item.status == "running"]
        return {
            "batch_id": self.batch_id,
            "mode": self.mode,
            "password_length": self.password_length,
            "auto_close_browser": self.auto_close_browser,
            "status": self.status,
            "total": total,
            "completed_count": completed_count,
            "success_count": success_count,
            "failed_count": failed_count,
            "cancelled_count": cancelled_count,
            "skipped_count": skipped_count,
            "running_count": running_count,
            "pending_count": pending_count,
            "active_account_id": running_ids[0] if running_ids else None,
            "active_account_ids": running_ids,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "items": [item.to_dict() for item in self.items],
        }


class PasswordBatchManager:
    """管理单次与批量修改 Google 账号密码的后台队列。"""

    def __init__(self, retention_seconds: float = BATCH_RETENTION_SECONDS):
        self._retention_seconds = retention_seconds
        self._batches: dict[str, PasswordBatchJob] = {}
        self._discard_when_finished: set[str] = set()

    def _prune_expired(self) -> None:
        now = time.time()
        expired = [
            bid
            for bid, batch in self._batches.items()
            if not batch.is_running
            and batch.finished_at is not None
            and (now - batch.finished_at) > self._retention_seconds
        ]
        for bid in expired:
            self._batches.pop(bid, None)
            self._discard_when_finished.discard(bid)

        # 账号删除后，关联批次在运行期间仍可展示；一旦结束即彻底清除，
        # 避免空账号页或新批次任务继续看到旧结果。
        for bid in list(self._discard_when_finished):
            batch = self._batches.get(bid)
            if batch is None or not batch.is_running:
                self._batches.pop(bid, None)
                self._discard_when_finished.discard(bid)

    def discard_deleted_accounts(self, account_ids: Iterable[int]) -> None:
        """清除包含已删除账号的批次结果。

        已结束批次立即移除；仍在运行的批次先保留进度，结束后由
        ``_prune_expired`` 自动回收，避免把已删除账号的旧结果重新带回页面。
        """
        deleted_ids = {int(account_id) for account_id in account_ids}
        if not deleted_ids:
            return
        self._prune_expired()
        for batch_id, batch in list(self._batches.items()):
            if not any(item.account_id in deleted_ids for item in batch.items):
                continue
            if batch.is_running:
                if all(item.account_id in deleted_ids for item in batch.items):
                    # 所有账号都已删除：立即停止后台任务并从结果列表中移除，
                    # 运行中的浏览器会通过取消令牌自行收尾。
                    batch.cancel_token.cancel()
                    self._batches.pop(batch_id, None)
                else:
                    self._discard_when_finished.add(batch_id)
            else:
                self._batches.pop(batch_id, None)

    def start_batch(
        self,
        *,
        account_ids: list[int],
        mode: PasswordChangeMode = "random_each",
        length: int = PASSWORD_DEFAULT_LENGTH,
        new_password: str = "",
        auto_close_browser: bool = True,
    ) -> PasswordBatchJob:
        """校验参数并启动单次或批量改密后台任务。"""
        self._prune_expired()

        dedup_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in account_ids:
            aid = int(raw_id)
            if aid not in seen:
                seen.add(aid)
                dedup_ids.append(aid)
        if not dedup_ids:
            raise ValueError("请至少选择一个账号")

        normalized_mode = (mode or "random_each").strip().lower()
        if normalized_mode not in ("random_each", "random_shared", "custom"):
            raise ValueError(f"不支持的改密模式: {mode}")

        resolved_length = PASSWORD_DEFAULT_LENGTH
        shared_password = ""
        if normalized_mode == "random_each":
            resolved_length = validate_password_length(length)
        elif normalized_mode == "random_shared":
            if new_password:
                shared_password = validate_new_password(new_password)
                resolved_length = len(shared_password)
            else:
                resolved_length = validate_password_length(length)
                shared_password = generate_random_password(resolved_length)
        else:
            shared_password = validate_new_password(new_password)
            resolved_length = len(shared_password)

        with get_db_session() as db:
            rows = db.query(Account).filter(Account.id.in_(dedup_ids)).all()
            accounts_by_id = {row.id: row for row in rows}
            missing = [aid for aid in dedup_ids if aid not in accounts_by_id]
            if missing:
                raise ValueError(f"以下账号不存在: {', '.join(str(x) for x in missing)}")
            items = [
                PasswordBatchItem(account_id=aid, email=accounts_by_id[aid].email)
                for aid in dedup_ids
            ]

        batch = PasswordBatchJob(
            batch_id=uuid.uuid4().hex,
            mode=normalized_mode,  # type: ignore[arg-type]
            password_length=resolved_length,
            shared_password=shared_password,
            auto_close_browser=bool(auto_close_browser),
            items=items,
        )
        self._batches[batch.batch_id] = batch
        batch._task = asyncio.create_task(
            self._run_batch(batch),
            name=f"accops-password-batch-{batch.batch_id[:8]}",
        )
        return batch

    def retry_batch(
        self,
        batch_id: str,
        *,
        account_ids: list[int] | None = None,
    ) -> PasswordBatchJob:
        """沿用原批次对象、模式与密码配置，在原批次内重排队失败/取消账号。"""
        self._prune_expired()
        source = self._batches.get(batch_id)
        if source is None:
            raise PasswordBatchNotFoundError("原改密任务不存在或已过期，请重新发起改密")
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise PasswordBatchConflictError("批量改密任务所在事件循环不可用，无法重试") from exc

        source_items_by_id = {item.account_id: item for item in source.items}
        was_running = source.is_running

        if was_running and source.cancel_token.is_cancelled:
            raise PasswordBatchConflictError("原改密任务正在取消中，请稍候")
        if was_running and not account_ids:
            raise PasswordBatchConflictError("原改密任务仍在执行中，请等待完成或停止后再重试全部失败账号")

        target_items: list[PasswordBatchItem] = []
        if account_ids:
            seen: set[int] = set()
            for raw_id in account_ids:
                aid = int(raw_id)
                if aid in seen:
                    continue
                seen.add(aid)
                item = source_items_by_id.get(aid)
                if item is None:
                    raise ValueError(f"账号 {aid} 不属于原改密任务")
                if item.status == "success":
                    raise ValueError(f"账号 {item.email} 已完成修改密码，无需重试")
                if item.status == "skipped":
                    raise ValueError(f"账号 {item.email} 已判定为废弃号，不能重试")
                if item.status in ("pending", "running"):
                    raise PasswordBatchConflictError(
                        f"账号 {item.email} 正在改密中，请等待本次尝试结束"
                    )
                target_items.append(item)
        else:
            target_items = [
                item for item in source.items if item.status in ("failed", "cancelled")
            ]
        if not target_items:
            raise ValueError("该改密任务没有可重试的失败或已取消账号")

        for item in target_items:
            running_job = automation_job_manager.get_job(item.account_id)
            if running_job is not None and running_job.is_running:
                raise PasswordBatchConflictError(
                    f"账号 {item.email} 正在执行其他自动化任务，请稍候"
                )

        for item in target_items:
            self._reset_item_for_retry(item)

        if was_running:
            # 批次仍在并行执行时直接重新排队，不打断其他账号。
            for item in target_items:
                self._schedule_item(source, item)
            return source

        # 已结束的批次同样在原批次对象上续跑：保留原批次的账号列表、成功结果、
        # 模式与密码配置，只重置本次需要重试的账号，避免人工验证后变成新的单账号任务。
        source.status = "running"
        source.finished_at = None
        source.cancel_token = CancellationToken()
        source._loop = running_loop
        source._semaphore = None
        source._task = running_loop.create_task(
            self._run_batch(source),
            name=f"accops-password-batch-{source.batch_id[:8]}",
        )
        return source

    @staticmethod
    def _resolve_batch_concurrency() -> int:
        """读取浏览器并发设置；0 表示不限并发，测试替身缺省时回退为 3。"""
        getter = getattr(browser_manager, "_get_max_concurrent_browsers", None)
        if callable(getter):
            try:
                value = int(getter())
                if value >= 0:
                    return value
            except Exception:
                pass
        return 3

    def _ensure_semaphore(self, batch: PasswordBatchJob) -> asyncio.Semaphore | None:
        if batch._semaphore is None:
            limit = self._resolve_batch_concurrency()
            if limit > 0:
                batch._semaphore = asyncio.Semaphore(limit)
        return batch._semaphore

    @staticmethod
    def _reset_item_for_retry(item: PasswordBatchItem) -> None:
        item.status = "pending"
        item.new_password = ""
        item.password_length = 0
        item.message = ""
        item.error_code = ""
        item.needs_manual = False
        item.current_url = ""
        item.steps = []
        item.started_at = None
        item.finished_at = None
        item.duration_ms = 0

    @staticmethod
    def _mark_item_cancelled(item: PasswordBatchItem) -> None:
        if item.status in ("pending", "running"):
            item.status = "cancelled"
            item.error_code = ErrorCode.CANCELLED.value
            item.message = "操作已取消"
            if item.finished_at is None:
                item.finished_at = time.time()
            if item.started_at is not None:
                item.duration_ms = int((item.finished_at - item.started_at) * 1000)

    def _schedule_item(self, batch: PasswordBatchJob, item: PasswordBatchItem) -> None:
        """把单个账号排入批次的并行调度队列；配置为 0 时不经过信号量限流。"""
        loop = batch._loop
        if loop is None or loop.is_closed():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError as exc:
                raise PasswordBatchConflictError("批量改密任务所在事件循环不可用，无法重试") from exc
            batch._loop = loop
        self._ensure_semaphore(batch)
        task = loop.create_task(
            self._run_item_guarded(batch, item),
            name=f"accops-password-batch-{batch.batch_id[:8]}-{item.account_id}",
        )
        batch._item_tasks[item.account_id] = task

    async def _run_item_guarded(
        self,
        batch: PasswordBatchJob,
        item: PasswordBatchItem,
    ) -> None:
        try:
            if batch.cancel_token.is_cancelled:
                self._mark_item_cancelled(item)
                return
            semaphore = self._ensure_semaphore(batch)
            if semaphore is None:
                if batch.cancel_token.is_cancelled:
                    self._mark_item_cancelled(item)
                    return
                await self._run_single_item(batch, item)
            else:
                async with semaphore:
                    if batch.cancel_token.is_cancelled:
                        self._mark_item_cancelled(item)
                        return
                    await self._run_single_item(batch, item)
        except asyncio.CancelledError:
            self._mark_item_cancelled(item)
            raise
        except Exception as exc:
            logger.exception("[password-batch] account=%s 调度异常", item.account_id)
            if item.status in ("pending", "running"):
                item.status = "failed"
                item.message = f"执行异常: {str(exc)[:200]}"
                item.finished_at = time.time()
        finally:
            current = asyncio.current_task()
            if current is not None and batch._item_tasks.get(item.account_id) is current:
                batch._item_tasks.pop(item.account_id, None)

    async def _run_single_item(
        self,
        batch: PasswordBatchJob,
        item: PasswordBatchItem,
    ) -> None:
        item.status = "running"
        item.started_at = time.time()

        try:
            with get_db_session() as db:
                account = db.query(Account).filter(Account.id == item.account_id).first()
                if not account:
                    item.status = "failed"
                    item.message = "账号不存在或已被删除"
                    return
                if (getattr(account, "status", "") or "") == "abandoned":
                    item.status = "skipped"
                    item.error_code = ErrorCode.ACCOUNT_ABANDONED.value
                    item.message = "账号已判定为废弃号，已停止并跳过"
                    item.needs_manual = False
                    return
                email = account.email
                current_password = decrypt_field(account.password)
                totp_secret = decrypt_field(account.totp_secret) or ""
                recovery_email = decrypt_field(account.recovery_email) or ""

            try:
                target_password = resolve_target_password(
                    batch.mode,
                    length=batch.password_length,
                    new_password=batch.shared_password,
                    current_password=current_password,
                )
            except ValueError as exc:
                item.status = "failed"
                item.message = str(exc)
                return

            profile, was_running = ensure_account_browser_profile(item.account_id)
            item.profile_id = profile.id

            async def _job_runner(job: AutomationJob) -> None:
                sink = _DualEventSink(job, item)
                auto_launched = False
                unlink_batch_cancel = batch.cancel_token.add_callback(job.cancel_token.cancel)
                try:
                    if batch.cancel_token.is_cancelled:
                        job.cancel_token.cancel()
                    job.cancel_token.check()

                    if not was_running and not browser_manager.is_running(profile.id):
                        await sink.send_json({
                            "type": "step",
                            "step": 0,
                            "name": "启动浏览器",
                            "status": "running",
                            "message": f"Profile #{profile.id}",
                        })
                        await browser_manager.launch(
                            profile,
                            headless=False,
                            wait_timeout=120.0,
                            cancel_token=job.cancel_token,
                        )
                        auto_launched = True
                        await sink.send_json({
                            "type": "step",
                            "step": 0,
                            "name": "启动浏览器",
                            "status": "ok",
                            "message": "浏览器已就绪",
                        })
                        item._auto_launched = True

                    acquire_act = getattr(browser_manager, "acquire_activity", None)
                    if callable(acquire_act):
                        try:
                            acquire_act(profile.id, action=ACTION_CHANGE_PASSWORD)
                        except TypeError:
                            acquire_act(profile.id)
                    msg_queue: queue.Queue = queue.Queue()
                    on_step = create_step_handler(msg_queue)
                    task = asyncio.ensure_future(
                        run_change_password(
                            profile.id,
                            email,
                            current_password,
                            target_password,
                            totp_secret,
                            recovery_email,
                            on_step=on_step,
                            cancel_token=job.cancel_token,
                        )
                    )
                    drained = await drain_task_queue(sink, msg_queue, task, job.cancel_token)
                    if not drained or job.cancel_token.is_cancelled or batch.cancel_token.is_cancelled:
                        item.status = "cancelled"
                        item.error_code = ErrorCode.CANCELLED.value
                        item.message = "操作已取消"
                        await job.send_json({
                            "type": "result",
                            "success": False,
                            "message": item.message,
                            "error_code": ErrorCode.CANCELLED.value,
                            "duration_ms": int((time.time() - (item.started_at or time.time())) * 1000),
                        })
                        return

                    result, error_message = get_task_result(task)

                    if not result:
                        exc = task.exception() if (task.done() and not task.cancelled()) else None
                        if isinstance(exc, CancelledError) or job.cancel_token.is_cancelled or batch.cancel_token.is_cancelled:
                            item.status = "cancelled"
                            item.error_code = ErrorCode.CANCELLED.value
                            item.message = "操作已取消"
                            payload_err: dict[str, Any] = {
                                "type": "result",
                                "success": False,
                                "message": item.message,
                                "error_code": ErrorCode.CANCELLED.value,
                                "duration_ms": int((time.time() - (item.started_at or time.time())) * 1000),
                            }
                        else:
                            item.status = "failed"
                            item.message = f"操作异常: {error_message}"
                            payload_err = {
                                "type": "result",
                                "success": False,
                                "message": item.message,
                                "duration_ms": int((time.time() - (item.started_at or time.time())) * 1000),
                            }
                        await job.send_json(payload_err)
                        return

                    if result.success:
                        update_account_fields(
                            item.account_id,
                            password=target_password,
                            password_changed_at=datetime.now(UTC),
                        )
                        save_browser_cookies(item.account_id, profile.id)
                        item.status = "success"
                        item.new_password = target_password
                        item.password_length = len(target_password)
                        item.message = result.message or f"密码修改成功: {email}"
                    else:
                        is_cancelled = job.cancel_token.is_cancelled or batch.cancel_token.is_cancelled
                        if result.error_code == ErrorCode.ACCOUNT_ABANDONED:
                            disable_manual_handoff(result)
                            mark_account_abandoned(item.account_id)
                            item.status = "skipped"
                            item.message = "账号已判定为废弃号，已停止并跳过"
                            item.error_code = ErrorCode.ACCOUNT_ABANDONED.value
                            item.needs_manual = False
                        else:
                            item.status = "cancelled" if is_cancelled else "failed"
                            item.message = result.message or "修改密码失败"
                            item.error_code = result.error_code.value if result.error_code else ""
                            item.needs_manual = bool(result.extra and result.extra.get("needs_manual"))
                        item.current_url = str((result.extra or {}).get("current_url") or "")

                    payload: dict[str, Any] = {
                        "type": "result",
                        "success": result.success,
                        "message": item.message,
                        "duration_ms": result.duration_ms,
                    }
                    if result.extra:
                        payload["extra"] = dict(result.extra)
                    if result.error_code is not None:
                        payload["error_code"] = result.error_code.value
                    await job.send_json(payload)
                except CancelledError:
                    item.status = "cancelled"
                    item.error_code = ErrorCode.CANCELLED.value
                    item.message = "操作已取消"
                    await job.send_json({
                        "type": "result",
                        "success": False,
                        "message": item.message,
                        "error_code": ErrorCode.CANCELLED.value,
                        "duration_ms": int((time.time() - (item.started_at or time.time())) * 1000),
                    })
                except Exception as exc:
                    logger.exception("[password-batch] account=%s 执行异常", item.account_id)
                    item.status = "failed"
                    item.message = f"改密执行异常: {str(exc)[:200]}"
                    await job.send_json({
                        "type": "result",
                        "success": False,
                        "message": item.message,
                        "duration_ms": int((time.time() - (item.started_at or time.time())) * 1000),
                    })
                finally:
                    unlink_batch_cancel()
                    # 无论单账号还是批量/并行，只要触发人机验证就保留浏览器等待远程桌面人工接管
                    keep_open_for_manual = item.status == "failed" and item.needs_manual
                    release_act = getattr(browser_manager, "release_activity", None)
                    if callable(release_act):
                        release_act(
                            profile.id,
                            needs_manual=keep_open_for_manual,
                            manual_reason=item.message if keep_open_for_manual else "",
                        )
                    owns_browser = auto_launched or item._auto_launched
                    if (
                        owns_browser
                        and batch.auto_close_browser
                        and not keep_open_for_manual
                        and browser_manager.is_running(profile.id)
                    ):
                        try:
                            try:
                                await browser_manager.stop(profile.id, clear_account_job=False)
                            except TypeError:
                                await browser_manager.stop(profile.id)
                        except Exception as stop_exc:
                            logger.warning(
                                "[password-batch] 自动关闭浏览器失败 profile=%s: %s",
                                profile.id,
                                stop_exc,
                            )

            try:
                job = automation_job_manager.start_job(
                    account_id=item.account_id,
                    account_email=item.email,
                    action=ACTION_CHANGE_PASSWORD,
                    op_key=ACTION_CHANGE_PASSWORD,
                    runner=_job_runner,
                )
            except JobAlreadyRunningError as exc:
                item.status = "failed"
                item.message = str(exc)
                return

            batch._active_jobs[item.account_id] = job
            try:
                if job._task is not None:
                    await job._task
                if item.status == "running" and (
                    job.status == "cancelled"
                    or job.cancel_token.is_cancelled
                    or batch.cancel_token.is_cancelled
                ):
                    item.status = "cancelled"
                    item.error_code = ErrorCode.CANCELLED.value
                    item.message = "操作已取消"
            finally:
                if batch._active_jobs.get(item.account_id) is job:
                    batch._active_jobs.pop(item.account_id, None)
        except asyncio.CancelledError:
            item.status = "cancelled"
            item.error_code = ErrorCode.CANCELLED.value
            item.message = "操作已取消"
            raise
        except Exception as exc:
            logger.exception("[password-batch] 准备账号 %s 失败", item.account_id)
            item.status = "failed"
            item.message = f"执行异常: {str(exc)[:200]}"
        finally:
            item.finished_at = time.time()
            if item.started_at is not None:
                item.duration_ms = int((item.finished_at - item.started_at) * 1000)

    async def _run_batch(self, batch: PasswordBatchJob) -> None:
        batch._loop = asyncio.get_running_loop()
        self._ensure_semaphore(batch)
        try:
            while True:
                if batch.cancel_token.is_cancelled:
                    for item in batch.items:
                        if item.status == "pending":
                            item.status = "cancelled"
                            item.error_code = ErrorCode.CANCELLED.value
                            item.message = "批量任务已取消"
                            if item.finished_at is None:
                                item.finished_at = time.time()
                else:
                    # 调度所有尚未开始的 items；并行度由信号量按浏览器上限收敛。
                    # 运行中 retry 重新入队的 item 也会在这里被拾起。
                    for item in batch.items:
                        if item.status == "pending" and item.account_id not in batch._item_tasks:
                            self._schedule_item(batch, item)
                active_tasks = [
                    task for task in batch._item_tasks.values() if not task.done()
                ]
                if not active_tasks:
                    break
                await asyncio.wait(active_tasks, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            batch.cancel_token.cancel()
            for task in list(batch._item_tasks.values()):
                if not task.done():
                    task.cancel()
            if batch._item_tasks:
                await asyncio.gather(*list(batch._item_tasks.values()), return_exceptions=True)
            for item in batch.items:
                if item.status in ("pending", "running"):
                    item.status = "cancelled"
                    item.error_code = ErrorCode.CANCELLED.value
                    item.message = "操作已取消"
                    item.finished_at = time.time()
        finally:
            batch._semaphore = None
            batch.finished_at = time.time()
            success_count = sum(1 for i in batch.items if i.status == "success")
            failed_count = sum(1 for i in batch.items if i.status == "failed")
            cancelled_count = sum(1 for i in batch.items if i.status == "cancelled")
            skipped_count = sum(1 for i in batch.items if i.status == "skipped")
            if batch.cancel_token.is_cancelled and success_count == 0 and failed_count == 0:
                batch.status = "cancelled"
            elif success_count == len(batch.items):
                batch.status = "completed"
            elif success_count > 0 or (skipped_count > 0 and failed_count > 0):
                batch.status = "partial"
            elif cancelled_count > 0 and failed_count == 0:
                batch.status = "cancelled"
            else:
                batch.status = "failed"

    def get_batch(self, batch_id: str) -> PasswordBatchJob | None:
        self._prune_expired()
        return self._batches.get(batch_id)

    def list_batches(self) -> list[dict[str, Any]]:
        self._prune_expired()
        batches = sorted(
            self._batches.values(),
            key=lambda b: b.started_at,
            reverse=True,
        )
        return [b.to_snapshot() for b in batches]

    async def cancel_batch(self, batch_id: str) -> bool:
        self._prune_expired()
        batch = self._batches.get(batch_id)
        if batch is None:
            return False
        return await batch.request_cancel()

    async def shutdown(self) -> None:
        tasks: list[asyncio.Task[Any]] = []
        for batch in list(self._batches.values()):
            if batch.is_running:
                await batch.request_cancel()
                if batch._task and not batch._task.done():
                    batch._task.cancel()
                    tasks.append(batch._task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def clear(self) -> None:
        """测试用：清空所有批量改密任务。"""
        self._batches.clear()
        self._discard_when_finished.clear()


password_batch_manager = PasswordBatchManager()

__all__ = [
    "PasswordBatchItem",
    "PasswordBatchJob",
    "PasswordBatchManager",
    "PasswordBatchConflictError",
    "PasswordBatchNotFoundError",
    "PasswordChangeMode",
    "ensure_account_browser_profile",
    "password_batch_manager",
]
