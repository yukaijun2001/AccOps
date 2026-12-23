"""单次 / 批量修改 Google 账号密码的后台任务托管。

特性：
- 支持单账号与多账号顺序执行（避免容器内同时拉起大量 Chromium 导致 OOM）
- 浏览器未启动时自动创建/复用配置并拉起，完成后按策略自动关闭新启动的浏览器
  （原本已运行的浏览器保持不变；单账号遇到人机/人工验证时保留浏览器便于 noVNC 接管）
- 每个账号同步接入 AutomationJobManager，因此仪表盘、任务列表和页面刷新恢复均保持一致
- 仅在 Google 明确确认改密成功后，才落库新密码并刷新 Cookies；失败绝不覆盖原密码
"""
from __future__ import annotations

import asyncio
import logging
import queue
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy.orm import joinedload

from core.constants import ACTION_CHANGE_PASSWORD
from models.database import get_db_session
from models.orm import Account, BrowserProfile
from services.account import update_account_fields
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
ItemStatus = Literal["pending", "running", "success", "failed", "cancelled"]

BATCH_RETENTION_SECONDS = 1800.0


class PasswordBatchNotFoundError(LookupError):
    """原改密批次不存在或已过期。"""


class PasswordBatchConflictError(RuntimeError):
    """原改密批次或目标账号当前正在执行任务，暂不可重试。"""


def ensure_account_browser_profile(account_id: int) -> tuple[BrowserProfile, bool]:
    """查找或创建账号关联的浏览器配置，返回 (detached BrowserProfile, was_running)。"""
    with get_db_session() as db:
        profiles = (
            db.query(BrowserProfile)
            .options(joinedload(BrowserProfile.account))
            .filter(BrowserProfile.account_id == account_id)
            .all()
        )
        profile = None
        for candidate in profiles:
            if browser_manager.is_running(candidate.id):
                profile = candidate
                break
        if profile is None and profiles:
            profile = profiles[-1]
        if profile is None:
            account = db.query(Account).filter(Account.id == account_id).first()
            profile = BrowserProfile(
                name=account.email if account else str(account_id),
                account_id=account_id,
            )
            db.add(profile)
            db.commit()
            db.refresh(profile)
            profile = (
                db.query(BrowserProfile)
                .options(joinedload(BrowserProfile.account))
                .filter(BrowserProfile.id == profile.id)
                .first()
            )
        _ = profile.account
        db.expunge_all()
        return profile, browser_manager.is_running(profile.id)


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
    active_account_id: int | None = None
    _active_job: AutomationJob | None = field(default=None, repr=False)
    _task: asyncio.Task[Any] | None = field(default=None, repr=False)

    @property
    def is_running(self) -> bool:
        return self.status == "running"

    async def request_cancel(self) -> bool:
        if not self.is_running:
            return False
        self.cancel_token.cancel()
        if self._active_job is not None and self._active_job.is_running:
            await self._active_job.request_cancel()
        return True

    def to_snapshot(self) -> dict[str, Any]:
        total = len(self.items)
        success_count = sum(1 for item in self.items if item.status == "success")
        failed_count = sum(1 for item in self.items if item.status == "failed")
        cancelled_count = sum(1 for item in self.items if item.status == "cancelled")
        running_count = sum(1 for item in self.items if item.status == "running")
        pending_count = sum(1 for item in self.items if item.status == "pending")
        completed_count = success_count + failed_count + cancelled_count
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
            "running_count": running_count,
            "pending_count": pending_count,
            "active_account_id": self.active_account_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "items": [item.to_dict() for item in self.items],
        }


class PasswordBatchManager:
    """管理单次与批量修改 Google 账号密码的后台队列。"""

    def __init__(self, retention_seconds: float = BATCH_RETENTION_SECONDS):
        self._retention_seconds = retention_seconds
        self._batches: dict[str, PasswordBatchJob] = {}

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
        """沿用原批次的模式与密码配置，重新启动失败/取消账号的改密任务。"""
        self._prune_expired()
        source = self._batches.get(batch_id)
        if source is None:
            raise PasswordBatchNotFoundError("原改密任务不存在或已过期，请重新发起改密")
        if source.is_running:
            raise PasswordBatchConflictError("原改密任务仍在执行中，请先等待完成或停止后再重试")

        source_items_by_id = {item.account_id: item for item in source.items}
        if account_ids:
            target_ids: list[int] = []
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
                target_ids.append(aid)
        else:
            target_ids = [
                item.account_id
                for item in source.items
                if item.status in ("failed", "cancelled")
            ]

        if not target_ids:
            raise ValueError("该改密任务没有可重试的失败或已取消账号")

        for aid in target_ids:
            running_job = automation_job_manager.get_job(aid)
            if running_job is not None and running_job.is_running:
                raise PasswordBatchConflictError(
                    f"账号 {source_items_by_id[aid].email} 正在执行其他自动化任务，请稍候"
                )

        return self.start_batch(
            account_ids=target_ids,
            mode=source.mode,
            length=source.password_length,
            new_password=source.shared_password if source.mode in ("random_shared", "custom") else "",
            auto_close_browser=source.auto_close_browser,
        )

    async def _run_single_item(
        self,
        batch: PasswordBatchJob,
        item: PasswordBatchItem,
    ) -> None:
        item.status = "running"
        item.started_at = time.time()
        batch.active_account_id = item.account_id

        try:
            with get_db_session() as db:
                account = db.query(Account).filter(Account.id == item.account_id).first()
                if not account:
                    item.status = "failed"
                    item.message = "账号不存在或已被删除"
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
                    keep_open_for_manual = (
                        len(batch.items) == 1
                        and item.status == "failed"
                        and item.needs_manual
                    )
                    release_act = getattr(browser_manager, "release_activity", None)
                    if callable(release_act):
                        release_act(
                            profile.id,
                            needs_manual=keep_open_for_manual,
                            manual_reason=item.message if keep_open_for_manual else "",
                        )
                    if (
                        auto_launched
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
                    action=ACTION_CHANGE_PASSWORD,
                    op_key=ACTION_CHANGE_PASSWORD,
                    runner=_job_runner,
                )
            except JobAlreadyRunningError as exc:
                item.status = "failed"
                item.message = str(exc)
                return

            batch._active_job = job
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
            batch._active_job = None
            item.finished_at = time.time()
            if item.started_at is not None:
                item.duration_ms = int((item.finished_at - item.started_at) * 1000)

    async def _run_batch(self, batch: PasswordBatchJob) -> None:
        try:
            for item in batch.items:
                if batch.cancel_token.is_cancelled:
                    item.status = "cancelled"
                    item.error_code = ErrorCode.CANCELLED.value
                    item.message = "批量任务已取消"
                    item.finished_at = time.time()
                    continue
                await self._run_single_item(batch, item)
        except asyncio.CancelledError:
            batch.cancel_token.cancel()
            for item in batch.items:
                if item.status in ("pending", "running"):
                    item.status = "cancelled"
                    item.error_code = ErrorCode.CANCELLED.value
                    item.message = "操作已取消"
                    item.finished_at = time.time()
        finally:
            batch.active_account_id = None
            batch.finished_at = time.time()
            success_count = sum(1 for i in batch.items if i.status == "success")
            failed_count = sum(1 for i in batch.items if i.status == "failed")
            cancelled_count = sum(1 for i in batch.items if i.status == "cancelled")
            if batch.cancel_token.is_cancelled and success_count == 0 and failed_count == 0:
                batch.status = "cancelled"
            elif success_count == len(batch.items):
                batch.status = "completed"
            elif success_count > 0:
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
