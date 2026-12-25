"""安全更新前的只读空闲检查，汇总进程内任务和浏览器状态。"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any


def _count_running_jobs(items: Iterable[dict[str, Any]]) -> int:
    return sum(1 for item in items if item.get("status") in ("queued", "running"))


def _count_running_batches(items: Iterable[dict[str, Any]]) -> int:
    return sum(1 for item in items if item.get("status") == "running")


def _non_negative_int(value: Any) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def collect_update_readiness(
    *,
    automation_jobs: list[dict[str, Any]] | None = None,
    change_batches: list[dict[str, Any]] | None = None,
    signout_batches: list[dict[str, Any]] | None = None,
    browser_summary: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """返回是否可安全重启；所有参数仅供测试注入，默认读取当前后端进程状态。"""

    if automation_jobs is None:
        from services.automation.job_manager import automation_job_manager

        automation_jobs = automation_job_manager.list_jobs()
    if change_batches is None:
        from services.automation.password_batch import password_batch_manager

        change_batches = password_batch_manager.list_batches()
    if signout_batches is None:
        from services.automation.device_signout_batch import device_signout_batch_manager

        signout_batches = device_signout_batch_manager.list_batches()
    if browser_summary is None:
        from services.browser import browser_manager

        browser_summary = browser_manager.get_pool_summary()

    active_jobs = _count_running_jobs(automation_jobs)
    active_change_batches = _count_running_batches(change_batches)
    active_signout_batches = _count_running_batches(signout_batches)
    busy_browsers = _non_negative_int(browser_summary.get("busy_count"))
    launching_browsers = _non_negative_int(browser_summary.get("launching_count"))
    waiting_manual_browsers = _non_negative_int(browser_summary.get("waiting_manual_count"))

    reasons: list[str] = []
    if active_jobs:
        reasons.append("automation_jobs")
    if active_change_batches:
        reasons.append("batch_change")
    if active_signout_batches:
        reasons.append("batch_signout")
    if busy_browsers or launching_browsers:
        reasons.append("browser_busy")
    if waiting_manual_browsers:
        reasons.append("browser_waiting_manual")

    return {
        "busy": bool(reasons),
        "reasons": reasons,
        "counts": {
            "active_jobs": active_jobs,
            "active_change_batches": active_change_batches,
            "active_signout_batches": active_signout_batches,
            "busy_browsers": busy_browsers,
            "launching_browsers": launching_browsers,
            "waiting_manual_browsers": waiting_manual_browsers,
        },
    }
