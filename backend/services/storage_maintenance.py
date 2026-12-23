"""后台自动存储维护服务：僵尸浏览器定时探活 + 自动缓存/孤儿目录/过期日志清理。"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from datetime import UTC, datetime
from typing import Any

from services import runtime_config
from services.browser import LOG_RETENTION_DAYS, ORPHAN_GRACE_SECONDS, browser_manager
from services.system_resources import get_memory_snapshot

logger = logging.getLogger(__name__)

BROWSER_RECLAIM_INTERVAL_SECONDS = 60.0
ZOMBIE_PRUNE_INTERVAL_SECONDS = 5 * 60.0
AUTO_CLEAN_INTERVAL_SECONDS = 24 * 60 * 60.0
AUTO_CLEAN_THRESHOLD_BYTES = 500 * 1024 * 1024
STARTUP_DELAY_SECONDS = 30.0

_LAST_CLEAN_CONFIG_KEY = "storage_last_auto_clean"
_FULL_CLEAN_TRIGGERS = frozenset({"startup", "scheduled", "threshold", "manual"})


def _load_active_profile_ids() -> set[int] | None:
    """查询数据库现存的全部 BrowserProfile ID；DB 未就绪时返回 None（保守跳过孤儿清理）。"""
    try:
        from models.database import get_db_session
        from models.orm import BrowserProfile

        with get_db_session() as db:
            return {row[0] for row in db.query(BrowserProfile.id).all()}
    except Exception as exc:
        logger.debug("[storage_maintenance] 读取 BrowserProfile 列表失败（跳过本轮清理）: %s", exc)
        return None


def _read_persisted_record() -> dict[str, Any] | None:
    try:
        from models.database import get_db_session
        from models.orm import Config

        with get_db_session() as db:
            row = db.query(Config).filter(Config.key == _LAST_CLEAN_CONFIG_KEY).first()
            if not row or not row.value:
                return None
            data = json.loads(row.value)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def _write_persisted_record(record: dict[str, Any]) -> None:
    try:
        from models.database import get_db_session
        from models.orm import Config

        serialized = json.dumps(record, ensure_ascii=False)
        with get_db_session() as db:
            row = db.query(Config).filter(Config.key == _LAST_CLEAN_CONFIG_KEY).first()
            if row:
                row.value = serialized
            else:
                db.add(Config(key=_LAST_CLEAN_CONFIG_KEY, value=serialized))
    except Exception as exc:
        logger.debug("[storage_maintenance] 持久化上次清理记录失败: %s", exc)


def _parse_iso_ts(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


class StorageMaintenanceService:
    """协调后台僵尸探活与自动存储清理循环。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event: asyncio.Event | None = None
        self._last_record: dict[str, Any] | None = None
        self._loaded_from_db = False
        self._last_full_clean_ts: float | None = None

    def reset_state(self) -> None:
        """测试用：清空内存缓存状态。"""
        with self._lock:
            self._last_record = None
            self._loaded_from_db = False
            self._last_full_clean_ts = None

    def get_last_record(self) -> dict[str, Any] | None:
        with self._lock:
            if not self._loaded_from_db:
                persisted = _read_persisted_record()
                self._loaded_from_db = True
                if persisted:
                    self._last_record = persisted
                    if persisted.get("trigger") in _FULL_CLEAN_TRIGGERS:
                        self._last_full_clean_ts = _parse_iso_ts(persisted.get("ran_at"))
            return dict(self._last_record) if self._last_record else None

    def record_cleanup(
        self,
        result: dict[str, Any],
        *,
        trigger: str,
        persist: bool = True,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        now = datetime.fromtimestamp(now_ts, tz=UTC) if now_ts is not None else datetime.now(UTC)
        record = {
            "ran_at": now.isoformat(),
            "trigger": trigger,
            "freed_bytes": int(result.get("freed_bytes", 0)),
            "cleaned_count": int(result.get("cleaned_count", 0)),
            "removed_orphans": int(result.get("removed_orphans", 0)),
            "cleaned_logs": int(result.get("cleaned_logs", 0)),
            "pruned_dead": int(result.get("pruned_dead", 0)),
        }
        with self._lock:
            self._last_record = record
            self._loaded_from_db = True
            if trigger in _FULL_CLEAN_TRIGGERS:
                self._last_full_clean_ts = now.timestamp()
        if persist:
            _write_persisted_record(record)
        return record

    async def run_tick(
        self,
        *,
        is_startup: bool = False,
        now_ts: float | None = None,
        orphan_grace_seconds: float = ORPHAN_GRACE_SECONDS,
    ) -> dict[str, Any] | None:
        """执行单次巡检：始终探活僵尸浏览器；满足周期/阈值条件时执行自动清理。"""
        pruned = await asyncio.to_thread(browser_manager.prune_dead_instances)
        if pruned:
            logger.info("[storage_maintenance] 自动巡检剔除 %d 个僵尸浏览器: %s", len(pruned), pruned)

        if not runtime_config.get_bool("auto_clean_storage"):
            return None

        active_ids = await asyncio.to_thread(_load_active_profile_ids)
        if active_ids is None:
            return None

        # 确保已从 DB 恢复上次全量清理时间
        self.get_last_record()

        current_ts = datetime.now(UTC).timestamp() if now_ts is None else now_ts
        last_full_ts = self._last_full_clean_ts
        due_by_interval = (
            last_full_ts is None or (current_ts - last_full_ts) >= AUTO_CLEAN_INTERVAL_SECONDS
        )

        stats = await asyncio.to_thread(
            browser_manager.get_storage_stats,
            active_profile_ids=active_ids,
            log_retention_days=LOG_RETENTION_DAYS,
        )
        reclaimable = (
            int(stats.get("cleanable_bytes", 0))
            + int(stats.get("orphan_bytes", 0))
            + int(stats.get("expired_logs_bytes", 0))
        )
        due_by_threshold = reclaimable >= AUTO_CLEAN_THRESHOLD_BYTES

        if not due_by_interval and not due_by_threshold:
            return None

        # 启动首检若没有任何可释放内容则不写空清理记录，仅记录本次巡检基准时间
        if is_startup and reclaimable == 0 and not pruned:
            with self._lock:
                self._last_full_clean_ts = current_ts
            return None

        trigger = (
            "threshold"
            if (due_by_threshold and not due_by_interval)
            else ("startup" if is_startup else "scheduled")
        )
        result = await asyncio.to_thread(
            browser_manager.clean_all_caches,
            active_profile_ids=active_ids,
            clean_orphans=True,
            orphan_grace_seconds=orphan_grace_seconds,
            clean_logs=True,
            log_retention_days=LOG_RETENTION_DAYS,
        )
        # 合并本轮前置探活剔除的僵尸数
        result["pruned_dead"] = int(result.get("pruned_dead", 0)) + len(pruned)
        return self.record_cleanup(result, trigger=trigger, now_ts=current_ts)

    async def run_browser_reclaim_tick(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """巡检内存水位并回收超时空闲 / RSS 超限 / 老化浏览器（不影响运行中与保护期内人工验证）。"""
        mem = await asyncio.to_thread(get_memory_snapshot)
        force_pressure = mem.available and mem.pressure_level in ("elevated", "high", "critical")
        result = await browser_manager.reclaim_idle_browsers(
            force_pressure=force_pressure,
            now_ts=now_ts,
        )
        if result.get("reclaimed_count"):
            logger.info(
                "[storage_maintenance] 自动回收 %d 个浏览器 (pressure=%s): %s",
                result["reclaimed_count"],
                mem.pressure_level,
                result.get("reasons"),
            )
        return result

    async def _loop(self) -> None:
        assert self._stop_event is not None
        try:
            # 服务启动后延迟执行首次巡检，避免争抢启动资源
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=STARTUP_DELAY_SECONDS)
                return
            except TimeoutError:
                pass

            is_startup = True
            last_storage_tick = 0.0
            while not self._stop_event.is_set():
                now_mono = time.monotonic()
                if is_startup or (now_mono - last_storage_tick) >= ZOMBIE_PRUNE_INTERVAL_SECONDS:
                    try:
                        await self.run_tick(is_startup=is_startup)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.warning("[storage_maintenance] 巡检执行异常: %s", exc)
                    last_storage_tick = now_mono
                    is_startup = False

                try:
                    await self.run_browser_reclaim_tick()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.warning("[storage_maintenance] 浏览器空闲回收巡检异常: %s", exc)

                try:
                    await asyncio.wait_for(
                        self._stop_event.wait(),
                        timeout=BROWSER_RECLAIM_INTERVAL_SECONDS,
                    )
                    return
                except TimeoutError:
                    continue
        except asyncio.CancelledError:
            return

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event = asyncio.Event()
        self._task = asyncio.create_task(self._loop(), name="accops-storage-maintenance")
        logger.info(
            "[storage_maintenance] 后台资源与存储维护任务已启动（浏览器巡检 %.0fs / 存储探活 %.0fs / 清理 %.0fh / 阈值 %.0fMB）",
            BROWSER_RECLAIM_INTERVAL_SECONDS,
            ZOMBIE_PRUNE_INTERVAL_SECONDS,
            AUTO_CLEAN_INTERVAL_SECONDS / 3600,
            AUTO_CLEAN_THRESHOLD_BYTES / 1024 / 1024,
        )

    async def stop(self) -> None:
        if self._stop_event is not None:
            self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None


storage_maintenance = StorageMaintenanceService()
