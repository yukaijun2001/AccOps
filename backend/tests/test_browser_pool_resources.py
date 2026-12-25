"""Track C 资源管理与浏览器并发池单元测试 + API 集成测试。

覆盖范围：
1. services/system_resources.py — cgroup v2/v1、/proc/meminfo、压力分级、进程树遍历/RSS/oom_score_adj/强杀
2. services/browser.py — 并发上限、LRU 淘汰、busy/waiting_manual 保护、临界内存拒绝、排队等待/取消、
   空闲/RSS/老化/超时回收、多余标签页清理、page.quit 超时强杀兜底、并发端口分配、池摘要
3. services/automation/job_manager.py — browser/http 双槽位隔离、动态配置读取、排队状态流转、排队取消
4. services/automation/orchestrator/swap.py — 自动拉起主号浏览器在子号启动前提前保存 Cookies 并释放
5. services/storage_maintenance.py — run_browser_reclaim_tick() 内存压力联动回收
6. routers/{settings,browser,dashboard}.py — 4 项池配置校验、/pool、/pool/reclaim-idle、429、dashboard resources_summary
"""
from __future__ import annotations

import asyncio
import contextlib
import os
import queue
import signal
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.constants import (
    ACTION_FAMILY_DISCOVER,
    ACTION_FAMILY_SHARE_ONE,
    ACTION_LOGIN,
    BROWSER_PORT_MAX,
    BROWSER_PORT_MIN,
)
from deps import create_access_token
from models.database import get_db
from models.orm import Account, Base, BrowserProfile
from routers import automation_ws
from routers import browser as browser_router
from routers import dashboard as dashboard_router
from routers import settings as settings_router
from services import browser as browser_mod
from services import runtime_config
from services import storage_maintenance as maint_mod
from services import system_resources as sysres
from services.automation import job_manager as jm_mod
from services.automation.orchestrator import swap as swap_mod
from services.automation.types import AutomationResult, CancellationToken, CancelledError
from services.browser import (
    BROWSER_AGED_MAX_LIFETIME_SECONDS,
    BROWSER_AGED_MAX_TASKS,
    BROWSER_RECLAIM_MIN_IDLE_SECONDS,
    BrowserInstance,
    BrowserManager,
    BrowserPoolFullError,
)
from services.system_resources import (
    CHROMIUM_OOM_SCORE_ADJ,
    MemorySnapshot,
    get_memory_snapshot,
    get_process_tree_rss_bytes,
    is_pid_alive,
    list_process_tree_pids,
    set_process_tree_oom_score_adj,
    terminate_process_tree,
)

MIB = 1024 * 1024
GIB = 1024 * MIB


# ── 测试辅助对象 ─────────────────────────────────────────


@dataclass
class _FakeTab:
    tab_id: str
    closed: bool = False

    def close(self) -> None:
        self.closed = True


@dataclass
class _FakePage:
    process_id: int
    tab_ids: list[str] = field(default_factory=lambda: ["tab-main"])
    tabs: dict[str, _FakeTab] = field(default_factory=dict)
    quit_called: bool = False
    quit_hook: Any = None
    cdp_calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def __post_init__(self) -> None:
        for tid in self.tab_ids:
            self.tabs.setdefault(tid, _FakeTab(tid))

    def get_tab(self, tab_id: str) -> _FakeTab | None:
        return self.tabs.get(tab_id)

    def run_cdp(self, cmd: str, **kwargs: Any) -> None:
        self.cdp_calls.append((cmd, kwargs))

    def quit(self) -> None:
        self.quit_called = True
        if callable(self.quit_hook):
            self.quit_hook(self)


def _make_memory_snapshot(
    *,
    available: bool = True,
    source: str = "cgroup_v2",
    used_mb: float = 1000.0,
    limit_mb: float = 4096.0,
    pressure_level: str | None = None,
) -> MemorySnapshot:
    if not available:
        return MemorySnapshot(
            available=False,
            source="unavailable",
            used_bytes=0,
            raw_used_bytes=0,
            inactive_file_bytes=0,
            limit_bytes=0,
            available_bytes=0,
            usage_percent=0.0,
            pressure_level="normal",
        )
    used_bytes = int(used_mb * MIB)
    limit_bytes = int(limit_mb * MIB)
    avail_bytes = max(0, limit_bytes - used_bytes)
    usage_pct = round(min(100.0, (used_bytes / limit_bytes) * 100.0), 1)
    level = pressure_level or sysres._classify_pressure(usage_pct)
    return MemorySnapshot(
        available=True,
        source=source,
        used_bytes=used_bytes,
        raw_used_bytes=used_bytes,
        inactive_file_bytes=0,
        limit_bytes=limit_bytes,
        available_bytes=avail_bytes,
        usage_percent=usage_pct,
        pressure_level=level,  # type: ignore[arg-type]
    )


def _write_fake_proc_entry(
    proc_root: Path,
    pid: int,
    *,
    ppid: int,
    comm: str = "chromium",
    rss_kb: int = 1024,
    create_oom_adj: bool = True,
) -> Path:
    pdir = proc_root / str(pid)
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "stat").write_text(f"{pid} ({comm}) S {ppid} 1 1 0 -1 4194304 0 0 0 0\n", encoding="utf-8")
    (pdir / "status").write_text(
        f"Name:\t{comm}\nState:\tS (sleeping)\nPid:\t{pid}\nPPid:\t{ppid}\nVmRSS:\t{rss_kb} kB\n",
        encoding="utf-8",
    )
    if create_oom_adj:
        (pdir / "oom_score_adj").write_text("0\n", encoding="utf-8")
    return pdir


def _make_profile(profile_id: int, account_id: int | None = None, email: str = "") -> BrowserProfile:
    bp = BrowserProfile(
        id=profile_id,
        name=email or f"profile-{profile_id}",
        account_id=account_id,
    )
    if email:
        bp.account = Account(id=account_id or profile_id, email=email, password="pw")
    return bp


# ============================================================
# 1. system_resources.py
# ============================================================


def test_memory_snapshot_cgroup_v2_subtracts_inactive_file(tmp_path: Path):
    cg = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    cg.mkdir()
    proc.mkdir()

    # raw_used=3 GiB, inactive_file=1 GiB -> effective_used=2 GiB / 4 GiB = 50.0%
    (cg / "memory.current").write_text(f"{3 * GIB}\n", encoding="utf-8")
    (cg / "memory.max").write_text(f"{4 * GIB}\n", encoding="utf-8")
    (cg / "memory.stat").write_text(
        f"anon {2 * GIB}\ninactive_file {1 * GIB}\nactive_file {128 * MIB}\n",
        encoding="utf-8",
    )

    snap = get_memory_snapshot(cgroup_root=cg, proc_root=proc)
    assert snap.available is True
    assert snap.source == "cgroup_v2"
    assert snap.raw_used_bytes == 3 * GIB
    assert snap.inactive_file_bytes == 1 * GIB
    assert snap.used_bytes == 2 * GIB
    assert snap.limit_bytes == 4 * GIB
    assert snap.available_bytes == 2 * GIB
    assert snap.usage_percent == 50.0
    assert snap.pressure_level == "normal"

    data = snap.to_dict()
    assert data["used_mb"] == 2048.0
    assert data["raw_used_mb"] == 3072.0
    assert data["limit_mb"] == 4096.0
    assert data["available_mb"] == 2048.0
    assert data["pressure_level"] == "normal"


def test_memory_snapshot_cgroup_v2_max_unlimited_falls_back_to_proc_meminfo(tmp_path: Path):
    cg = tmp_path / "cgroup"
    proc = tmp_path / "proc"
    cg.mkdir()
    proc.mkdir()

    (cg / "memory.current").write_text(f"{1 * GIB}\n", encoding="utf-8")
    (cg / "memory.max").write_text("max\n", encoding="utf-8")
    (proc / "meminfo").write_text(
        "MemTotal:        8388608 kB\n"
        "MemFree:          524288 kB\n"
        "MemAvailable:    2097152 kB\n",
        encoding="utf-8",
    )

    snap = get_memory_snapshot(cgroup_root=cg, proc_root=proc)
    assert snap.available is True
    assert snap.source == "proc_meminfo"
    assert snap.limit_bytes == 8 * GIB
    assert snap.available_bytes == 2 * GIB
    assert snap.used_bytes == 6 * GIB
    assert snap.usage_percent == 75.0
    assert snap.pressure_level == "elevated"


def test_memory_snapshot_cgroup_v1_parsing_and_unlimited_fallback(tmp_path: Path):
    cg = tmp_path / "cgroup"
    v1_mem = cg / "memory"
    proc = tmp_path / "proc"
    v1_mem.mkdir(parents=True)
    proc.mkdir()

    # total_inactive_file 优先于 inactive_file；(3.8 GiB - 0.3 GiB) / 4 GiB = 87.5% -> high
    (v1_mem / "memory.usage_in_bytes").write_text(f"{int(3.8 * GIB)}\n", encoding="utf-8")
    (v1_mem / "memory.limit_in_bytes").write_text(f"{4 * GIB}\n", encoding="utf-8")
    (v1_mem / "memory.stat").write_text(
        f"inactive_file {100 * MIB}\ntotal_inactive_file {int(0.3 * GIB)}\n",
        encoding="utf-8",
    )

    snap = get_memory_snapshot(cgroup_root=cg, proc_root=proc)
    assert snap.available is True
    assert snap.source == "cgroup_v1"
    assert snap.inactive_file_bytes == int(0.3 * GIB)
    assert snap.usage_percent == 87.5
    assert snap.pressure_level == "high"

    # cgroup v1 无上限超大值 (>= 1 PiB) 回退到 /proc/meminfo
    (v1_mem / "memory.limit_in_bytes").write_text("9223372036854771712\n", encoding="utf-8")
    (proc / "meminfo").write_text(
        "MemTotal:        4194304 kB\n"
        "MemAvailable:     314572 kB\n",
        encoding="utf-8",
    )
    snap_fallback = get_memory_snapshot(cgroup_root=cg, proc_root=proc)
    assert snap_fallback.available is True
    assert snap_fallback.source == "proc_meminfo"
    assert snap_fallback.limit_bytes == 4 * GIB
    assert snap_fallback.pressure_level == "critical"


def test_memory_snapshot_proc_meminfo_fallback_without_memavailable(tmp_path: Path):
    cg = tmp_path / "missing_cgroup"
    proc = tmp_path / "proc"
    proc.mkdir()

    # 缺少 MemAvailable 时，回退 MemFree + Buffers + Cached
    (proc / "meminfo").write_text(
        "MemTotal:        4194304 kB\n"
        "MemFree:         1048576 kB\n"
        "Buffers:          524288 kB\n"
        "Cached:           524288 kB\n",
        encoding="utf-8",
    )

    snap = get_memory_snapshot(cgroup_root=cg, proc_root=proc)
    assert snap.available is True
    assert snap.source == "proc_meminfo"
    assert snap.limit_bytes == 4 * GIB
    assert snap.available_bytes == 2 * GIB
    assert snap.used_bytes == 2 * GIB
    assert snap.usage_percent == 50.0
    assert snap.pressure_level == "normal"


@pytest.mark.parametrize(
    ("used_ratio", "expected_pct", "expected_level"),
    [
        (0.699, 69.9, "normal"),
        (0.700, 70.0, "elevated"),
        (0.849, 84.9, "elevated"),
        (0.850, 85.0, "high"),
        (0.899, 89.9, "high"),
        (0.900, 90.0, "critical"),
        (0.965, 96.5, "critical"),
    ],
)
def test_memory_snapshot_pressure_boundaries(
    tmp_path: Path,
    used_ratio: float,
    expected_pct: float,
    expected_level: str,
):
    cg = tmp_path / "cgroup"
    cg.mkdir()
    limit = 10_000 * MIB
    used = int(limit * used_ratio)
    (cg / "memory.current").write_text(f"{used}\n", encoding="utf-8")
    (cg / "memory.max").write_text(f"{limit}\n", encoding="utf-8")
    (cg / "memory.stat").write_text("inactive_file 0\n", encoding="utf-8")

    snap = get_memory_snapshot(cgroup_root=cg, proc_root=tmp_path / "no_proc")
    assert snap.available is True
    assert snap.usage_percent == expected_pct
    assert snap.pressure_level == expected_level


def test_memory_snapshot_unavailable_returns_safe_fallback(tmp_path: Path):
    snap = get_memory_snapshot(
        cgroup_root=tmp_path / "no_cg",
        proc_root=tmp_path / "no_proc",
    )
    assert snap.available is False
    assert snap.source == "unavailable"
    assert snap.used_bytes == 0
    assert snap.limit_bytes == 0
    assert snap.available_bytes == 0
    assert snap.usage_percent == 0.0
    assert snap.pressure_level == "normal"
    data = snap.to_dict()
    assert data["available"] is False
    assert data["used_mb"] == 0.0
    assert data["limit_mb"] == 0.0


def test_process_tree_traversal_and_rss_aggregation(tmp_path: Path):
    proc = tmp_path / "proc"
    proc.mkdir()
    # 含空格与嵌套括号的 comm 名必须被正确解析 PPID
    _write_fake_proc_entry(proc, 1000, ppid=1, comm="chromium", rss_kb=200_000)
    _write_fake_proc_entry(proc, 1001, ppid=1000, comm="chrome (gpu) worker", rss_kb=150_000)
    _write_fake_proc_entry(proc, 1002, ppid=1000, comm="renderer main", rss_kb=100_000)
    _write_fake_proc_entry(proc, 1003, ppid=1002, comm="utility (net)", rss_kb=50_000)
    _write_fake_proc_entry(proc, 2000, ppid=1, comm="uvicorn", rss_kb=999_999)

    pids = list_process_tree_pids(1000, proc_root=proc)
    assert set(pids) == {1000, 1001, 1002, 1003}
    assert pids[0] == 1000
    assert pids.index(1002) < pids.index(1003)

    rss_bytes = get_process_tree_rss_bytes(1000, proc_root=proc)
    assert rss_bytes == (200_000 + 150_000 + 100_000 + 50_000) * 1024

    assert list_process_tree_pids(None, proc_root=proc) == []
    assert list_process_tree_pids(0, proc_root=proc) == []
    assert get_process_tree_rss_bytes(0, proc_root=proc) == 0


def test_process_tree_rss_prefers_smaps_rollup_pss_and_falls_back_to_vmrss(tmp_path: Path):
    proc = tmp_path / "proc"
    proc.mkdir()

    # 模拟 Chromium 多进程共享二进制：VmRSS 累加虚高（500+300+50=850MB），实际 PSS 为 200+80+50=330MB
    p_root = _write_fake_proc_entry(proc, 4000, ppid=1, comm="chromium", rss_kb=500_000)
    (p_root / "smaps_rollup").write_text(
        "00400000-7fff00000000 ---p 00000000 00:00 0 [rollup]\n"
        "Rss:              500000 kB\n"
        "Pss:              200000 kB\n"
        "Shared_Clean:     300000 kB\n",
        encoding="utf-8",
    )
    p_child1 = _write_fake_proc_entry(proc, 4001, ppid=4000, comm="renderer", rss_kb=300_000)
    (p_child1 / "smaps_rollup").write_text(
        "00400000-7fff00000000 ---p 00000000 00:00 0 [rollup]\n"
        "Rss:              300000 kB\n"
        "Pss:               80000 kB\n",
        encoding="utf-8",
    )
    # 子进程 4002 无 smaps_rollup，自动回退读取 status 中的 VmRSS
    _write_fake_proc_entry(proc, 4002, ppid=4000, comm="utility", rss_kb=50_000)

    total_bytes = get_process_tree_rss_bytes(4000, proc_root=proc)
    assert total_bytes == (200_000 + 80_000 + 50_000) * 1024


def test_is_pid_alive_treats_zombie_proc_as_dead_and_reaps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    proc = tmp_path / "proc"
    proc.mkdir()

    # 僵尸进程 (Z) 在 Linux 上 os.kill(pid, 0) 会返回成功，必须被识别为死亡并触发 waitpid 回收
    zombie_dir = proc / "6001"
    zombie_dir.mkdir()
    (zombie_dir / "stat").write_text("6001 (chromium) Z 7 1 1 0 -1 4194304 0 0 0 0\n", encoding="utf-8")

    # 正常睡眠进程 (S) 应判为存活
    alive_dir = proc / "6002"
    alive_dir.mkdir()
    (alive_dir / "stat").write_text("6002 (chromium) S 7 1 1 0 -1 4194304 0 0 0 0\n", encoding="utf-8")

    reaped: list[int] = []
    monkeypatch.setattr(sysres.os, "kill", lambda pid, sig: None)
    monkeypatch.setattr(
        sysres,
        "reap_child_pid",
        lambda pid: reaped.append(pid) or True,
    )

    assert is_pid_alive(6001, proc_root=proc) is False
    assert reaped == [6001]
    assert is_pid_alive(6002, proc_root=proc) is True


def test_set_process_tree_oom_score_adj_writes_500_and_ignores_eperm_enoent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    proc = tmp_path / "proc"
    proc.mkdir()
    _write_fake_proc_entry(proc, 3000, ppid=1, comm="chromium")
    _write_fake_proc_entry(proc, 3001, ppid=3000, comm="renderer")
    _write_fake_proc_entry(proc, 3002, ppid=3000, comm="sandbox-eperm")
    _write_fake_proc_entry(proc, 3003, ppid=3000, comm="exited-enoent")

    real_write_text = Path.write_text

    def guarded_write_text(self: Path, data: str, *args: Any, **kwargs: Any) -> int:
        if self == proc / "3002" / "oom_score_adj":
            raise PermissionError("EPERM")
        if self == proc / "3003" / "oom_score_adj":
            raise FileNotFoundError("ENOENT")
        return real_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", guarded_write_text)

    adjusted = set_process_tree_oom_score_adj(3000, CHROMIUM_OOM_SCORE_ADJ, proc_root=proc)
    assert adjusted == 2
    assert (proc / "3000" / "oom_score_adj").read_text(encoding="utf-8") == "500\n"
    assert (proc / "3001" / "oom_score_adj").read_text(encoding="utf-8") == "500\n"
    assert (proc / "3002" / "oom_score_adj").read_text(encoding="utf-8") == "0\n"

    # 越界值钳位到 [-1000, 1000]
    assert set_process_tree_oom_score_adj(3000, 9999, proc_root=proc) == 2
    assert (proc / "3000" / "oom_score_adj").read_text(encoding="utf-8") == "1000\n"


def test_terminate_process_tree_sigterm_then_sigkill_and_protects_self(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    proc = tmp_path / "proc"
    proc.mkdir()
    _write_fake_proc_entry(proc, 5000, ppid=1, comm="chromium")
    _write_fake_proc_entry(proc, 5001, ppid=5000, comm="gpu")
    _write_fake_proc_entry(proc, 5002, ppid=5001, comm="worker")

    alive: set[int] = {5000, 5001, 5002}
    signals_sent: list[tuple[int, int]] = []
    forked_late = {"done": False}

    def fake_kill(pid: int, sig: int) -> None:
        if sig == 0:
            if pid not in alive:
                raise ProcessLookupError(pid)
            return
        signals_sent.append((pid, sig))
        if sig == signal.SIGTERM:
            # 5002 响应 SIGTERM 退出；5000/5001 顽固存活，且 5000 临时新 fork 出 5003
            if pid == 5002:
                alive.discard(5002)
            if pid == 5000 and not forked_late["done"]:
                forked_late["done"] = True
                _write_fake_proc_entry(proc, 5003, ppid=5000, comm="late-child")
                alive.add(5003)
        elif sig == signal.SIGKILL:
            alive.discard(pid)

    monkeypatch.setattr(sysres.os, "kill", fake_kill)

    res = terminate_process_tree(
        5000,
        graceful_timeout=0.15,
        kill_timeout=0.5,
        proc_root=proc,
    )

    sigterm_pids = [pid for pid, sig in signals_sent if sig == signal.SIGTERM]
    sigkill_pids = [pid for pid, sig in signals_sent if sig == signal.SIGKILL]

    # 先发子进程再发根进程
    assert sigterm_pids.index(5002) < sigterm_pids.index(5000)
    assert set(sigterm_pids) == {5000, 5001, 5002}
    # 已退出的 5002 不应收到 SIGKILL；残留 5000/5001 及新 fork 出的 5003 都收到 SIGKILL
    assert 5002 not in sigkill_pids
    assert set(sigkill_pids) == {5000, 5001, 5003}
    assert res["remaining_pids"] == []
    assert set(res["killed_pids"]) == {5000, 5001, 5003}

    # 绝不对 PID<=1 或当前进程发送信号
    signals_sent.clear()
    assert terminate_process_tree(1, proc_root=proc) == {
        "terminated_pids": [],
        "killed_pids": [],
        "remaining_pids": [],
    }
    assert terminate_process_tree(os.getpid(), proc_root=proc) == {
        "terminated_pids": [],
        "killed_pids": [],
        "remaining_pids": [],
    }
    assert signals_sent == []


# ============================================================
# 2. BrowserManager (backend/services/browser.py)
# ============================================================


@pytest.fixture
def isolated_browser_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """隔离 BrowserManager：假 WebPage + 假进程存活表 + 可控配置与内存水位。"""
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(browser_mod, "PROFILES_DIR", profiles_dir)
    monkeypatch.setattr(browser_mod, "POST_STOP_CLEAN_DELAY_SECONDS", 0.0)
    monkeypatch.setattr(browser_mod, "PAGE_QUIT_TIMEOUT_SECONDS", 0.08)

    alive_pids: set[int] = set()
    next_pid = {"val": 40_000}
    created_pages: list[_FakePage] = []
    saved_cookies: list[tuple[int | None, int]] = []
    config_values: dict[str, str] = {
        "headless_mode": "false",
        "auto_clean_storage": "false",
        "max_concurrent_browsers": "2",
        "browser_idle_timeout_minutes": "10",
        "browser_manual_wait_minutes": "20",
        "browser_max_rss_mb": "1200",
    }
    memory_box: dict[str, Any] = {
        "snapshot": _make_memory_snapshot(used_mb=1024, limit_mb=4096),
        "fn": None,
    }
    rss_by_pid: dict[int, int] = {}

    def fake_read_from_db(key: str) -> str:
        if key in config_values:
            return config_values[key]
        spec = runtime_config.KEYS.get(key)
        return spec.default if spec else ""

    def fake_webpage(chromium_options=None):
        pid = next_pid["val"]
        next_pid["val"] += 1
        alive_pids.add(pid)

        def _on_quit(page_obj: _FakePage) -> None:
            alive_pids.discard(page_obj.process_id)

        page = _FakePage(process_id=pid, quit_hook=_on_quit)
        created_pages.append(page)
        return page

    def fake_get_memory() -> MemorySnapshot:
        fn = memory_box["fn"]
        if callable(fn):
            return fn()
        return memory_box["snapshot"]

    def fake_save_cookies(self_mgr: BrowserManager, inst: BrowserInstance) -> bool:
        saved_cookies.append((inst.account_id, inst.profile_id))
        return True

    runtime_config.invalidate()
    monkeypatch.setattr(runtime_config, "_read_from_db", fake_read_from_db)
    monkeypatch.setattr(browser_mod, "WebPage", fake_webpage)
    monkeypatch.setattr(browser_mod, "get_memory_snapshot", fake_get_memory)
    monkeypatch.setattr(browser_mod, "get_process_tree_rss_bytes", lambda pid: rss_by_pid.get(pid or 0, 0))
    oom_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        browser_mod,
        "set_process_tree_oom_score_adj",
        lambda pid, adj=500: (oom_calls.append((pid, adj)), 1)[1],
    )
    monkeypatch.setattr(BrowserManager, "_process_alive", staticmethod(lambda pid: bool(pid and pid in alive_pids)))
    monkeypatch.setattr(BrowserManager, "_save_instance_cookies_best_effort", fake_save_cookies)

    mgr = BrowserManager()
    try:
        yield SimpleNamespace(
            manager=mgr,
            alive_pids=alive_pids,
            created_pages=created_pages,
            saved_cookies=saved_cookies,
            config_values=config_values,
            memory_box=memory_box,
            rss_by_pid=rss_by_pid,
            oom_calls=oom_calls,
            set_cfg=lambda k, v: (config_values.__setitem__(k, str(v)), runtime_config.invalidate(k)),
        )
    finally:
        runtime_config.invalidate()


def test_browser_manager_enforces_cap_and_lru_evicts_oldest_idle(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 2)

    async def _run():
        inst1 = await mgr.launch(_make_profile(1, account_id=101, email="a1@gmail.com"))
        inst2 = await mgr.launch(_make_profile(2, account_id=102, email="a2@gmail.com"))
        # 让 profile 2 比 profile 1 更旧，验证 LRU 淘汰真正最久未使用的实例
        inst1.last_active_at = 2000.0
        inst2.last_active_at = 1000.0

        inst3 = await mgr.launch(_make_profile(3, account_id=103, email="a3@gmail.com"), wait_timeout=0.0)
        assert inst3.profile_id == 3
        assert set(mgr.get_running_ids()) == {1, 3}
        assert inst2.page.quit_called is True
        assert inst1.page.quit_called is False
        assert (102, 2) in env.saved_cookies
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_zero_means_unlimited_concurrency(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 0)

    async def _run():
        for profile_id in range(1, 16):
            await mgr.launch(
                _make_profile(
                    profile_id,
                    account_id=100 + profile_id,
                    email=f"u{profile_id}@gmail.com",
                )
            )
        assert set(mgr.get_running_ids()) == set(range(1, 16))
        assert all(not page.quit_called for page in env.created_pages)
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_never_evicts_busy_or_unexpired_waiting_manual(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 2)
    env.set_cfg("browser_manual_wait_minutes", 20)

    async def _run():
        await mgr.launch(_make_profile(1, account_id=101, email="busy@gmail.com"))
        await mgr.launch(_make_profile(2, account_id=102, email="manual@gmail.com"))
        assert mgr.acquire_activity(1) is True
        assert mgr.mark_waiting_manual(2, "等待 reCAPTCHA") is True

        with pytest.raises(BrowserPoolFullError) as exc_info:
            await mgr.launch(_make_profile(3, account_id=103, email="new@gmail.com"), wait_timeout=0.0)
        assert exc_info.value.error_code == "browser_pool_full"
        assert set(mgr.get_running_ids()) == {1, 2}
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_evicts_expired_waiting_manual(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 2)
    env.set_cfg("browser_manual_wait_minutes", 20)

    async def _run():
        await mgr.launch(_make_profile(1, account_id=101, email="busy@gmail.com"))
        inst2 = await mgr.launch(_make_profile(2, account_id=102, email="expired@gmail.com"))
        mgr.acquire_activity(1)
        mgr.mark_waiting_manual(2, "超时人工验证")
        # 设为 25 分钟前（超过 20 分钟保护期）
        inst2.manual_since = time.time() - 25 * 60

        inst3 = await mgr.launch(_make_profile(3, account_id=103, email="new@gmail.com"), wait_timeout=0.0)
        assert inst3.profile_id == 3
        assert set(mgr.get_running_ids()) == {1, 3}
        assert (102, 2) in env.saved_cookies
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_critical_memory_pressure_eviction_and_rejection(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 4)

    async def _run():
        # 场景 A: 临界水位且无空闲浏览器 -> 直接报 memory_pressure
        env.memory_box["snapshot"] = _make_memory_snapshot(used_mb=3800, limit_mb=4096)  # 92.8% critical
        with pytest.raises(BrowserPoolFullError) as exc_a:
            await mgr.launch(_make_profile(1, account_id=101), wait_timeout=0.0)
        assert exc_a.value.error_code == "memory_pressure"

        # 场景 B: 先正常启动 1 个空闲浏览器，再进入持续临界水位 -> 淘汰空闲浏览器后仍临界 -> 拒绝启动
        env.memory_box["snapshot"] = _make_memory_snapshot(used_mb=1024, limit_mb=4096)
        await mgr.launch(_make_profile(1, account_id=101))
        env.memory_box["snapshot"] = _make_memory_snapshot(used_mb=3900, limit_mb=4096)  # 95.2% critical
        with pytest.raises(BrowserPoolFullError) as exc_b:
            await mgr.launch(_make_profile(2, account_id=102), wait_timeout=0.0)
        assert exc_b.value.error_code == "memory_pressure"
        # 空闲浏览器已被淘汰腾内存
        assert mgr.get_running_ids() == []
        assert (101, 1) in env.saved_cookies

        # 场景 C: 临界水位但淘汰空闲浏览器后内存降回正常 -> 允许启动新浏览器
        env.memory_box["snapshot"] = _make_memory_snapshot(used_mb=1024, limit_mb=4096)
        await mgr.launch(_make_profile(10, account_id=110))
        env.memory_box["fn"] = (
            lambda: _make_memory_snapshot(used_mb=3800, limit_mb=4096)
            if 10 in mgr._instances
            else _make_memory_snapshot(used_mb=2048, limit_mb=4096)
        )
        inst11 = await mgr.launch(_make_profile(11, account_id=111), wait_timeout=0.0)
        assert inst11.profile_id == 11
        assert mgr.get_running_ids() == [11]
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_wait_timeout_and_cancel_token(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 1)

    async def _run():
        # 1) wait_timeout > 0：槽位释放后顺利拉起
        await mgr.launch(_make_profile(1, account_id=101))
        mgr.acquire_activity(1)

        async def _release_soon():
            await asyncio.sleep(0.15)
            mgr.release_activity(1)
            await mgr.stop(1, auto_clean=False)

        releaser = asyncio.create_task(_release_soon())
        inst2 = await mgr.launch(_make_profile(2, account_id=102), wait_timeout=3.0)
        await releaser
        assert inst2.profile_id == 2
        assert mgr.get_running_ids() == [2]

        # 2) 等待期间响应 cancel_token，立即抛出 CancelledError
        mgr.acquire_activity(2)
        token = CancellationToken()

        async def _cancel_soon():
            await asyncio.sleep(0.15)
            token.cancel()

        canceller = asyncio.create_task(_cancel_soon())
        t0 = time.monotonic()
        with pytest.raises(CancelledError):
            await mgr.launch(_make_profile(3, account_id=103), wait_timeout=10.0, cancel_token=token)
        elapsed = time.monotonic() - t0
        await canceller
        assert elapsed < 2.0
        assert mgr.get_running_ids() == [2]
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_reclaim_idle_browsers_all_policies_and_tab_trim(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 10)
    env.set_cfg("browser_idle_timeout_minutes", 10)
    env.set_cfg("browser_manual_wait_minutes", 20)
    env.set_cfg("browser_max_rss_mb", 1000)

    async def _run():
        now = 100_000.0
        instances = {}
        for pid in range(1, 9):
            inst = await mgr.launch(_make_profile(pid, account_id=100 + pid))
            inst.created_at = now - 60
            inst.last_active_at = now - 60
            instances[pid] = inst

        # 1: busy（即使超时/超RSS/老化也不得回收或剪 tab）
        mgr.acquire_activity(1)
        instances[1].last_active_at = now - 3600
        instances[1].created_at = now - 7200
        instances[1].task_count = BROWSER_AGED_MAX_TASKS + 5
        env.rss_by_pid[instances[1].pid] = 2000 * MIB
        instances[1].page.tab_ids = ["t1", "t2", "t3"]
        instances[1].page.tabs = {t: _FakeTab(t) for t in instances[1].page.tab_ids}

        # 2: 未超时 waiting_manual（10 分钟 < 20 分钟）-> 保护不回收
        mgr.mark_waiting_manual(2, "captcha")
        instances[2].manual_since = now - 10 * 60

        # 3: 已超时 waiting_manual（25 分钟 >= 20 分钟）-> manual_timeout
        mgr.mark_waiting_manual(3, "expired captcha")
        instances[3].manual_since = now - 25 * 60

        # 4: 空闲超时（12 分钟 >= 10 分钟）-> idle_timeout
        instances[4].last_active_at = now - 12 * 60

        # 5: RSS 超限（1100 MB >= 1000 MB）-> rss_limit
        env.rss_by_pid[instances[5].pid] = 1100 * MIB

        # 6: 老化（任务数 >= BROWSER_AGED_MAX_TASKS）-> aged
        instances[6].task_count = BROWSER_AGED_MAX_TASKS

        # 7: 老化（存活时间 >= BROWSER_AGED_MAX_LIFETIME_SECONDS）-> aged
        instances[7].created_at = now - BROWSER_AGED_MAX_LIFETIME_SECONDS - 1

        # 8: 健康空闲，带 3 个标签页 -> 保留实例但关闭多余 2 个标签页
        instances[8].page.tab_ids = ["main", "extra-1", "extra-2"]
        instances[8].page.tabs = {t: _FakeTab(t) for t in instances[8].page.tab_ids}

        res = await mgr.reclaim_idle_browsers(force_pressure=False, now_ts=now)

        assert set(res["reclaimed_profile_ids"]) == {3, 4, 5, 6, 7}
        assert res["reclaimed_count"] == 5
        assert res["reasons"] == {
            3: "manual_timeout",
            4: "idle_timeout",
            5: "rss_limit",
            6: "aged",
            7: "aged",
        }
        assert res["trimmed_tabs"] == 2
        # 验证 8 号仅关闭多余标签，保留主标签
        assert instances[8].page.tabs["main"].closed is False
        assert instances[8].page.tabs["extra-1"].closed is True
        assert instances[8].page.tabs["extra-2"].closed is True
        # 验证 1 号 busy 的标签页未被触碰
        assert all(not tab.closed for tab in instances[1].page.tabs.values())
        # 剩余运行中实例仅 1、2、8
        assert set(mgr.get_running_ids()) == {1, 2, 8}
        # 被回收的实例都触发了回收前 Cookie 保存
        saved_pids = {pid for _acct, pid in env.saved_cookies}
        assert {3, 4, 5, 6, 7}.issubset(saved_pids)
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_reclaim_respects_zero_disable_and_force_pressure(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 4)
    env.set_cfg("browser_idle_timeout_minutes", 0)
    env.set_cfg("browser_max_rss_mb", 0)

    async def _run():
        now = 200_000.0
        inst1 = await mgr.launch(_make_profile(1, account_id=101))
        inst1.created_at = now - 100
        inst1.last_active_at = now - 3000  # 空闲 50 分钟
        env.rss_by_pid[inst1.pid] = 4096 * MIB  # 4 GiB

        # 0 表示禁用空闲超时与 RSS 回收（即便 force_pressure=True）
        res_disabled = await mgr.reclaim_idle_browsers(force_pressure=True, now_ts=now)
        assert res_disabled["reclaimed_count"] == 0
        assert mgr.get_running_ids() == [1]

        # 恢复 10 分钟空闲超时，空闲 6 分钟：正常不回收，force_pressure=True（阈值折半为 5 分钟）时回收
        env.set_cfg("browser_idle_timeout_minutes", 10)
        inst1.last_active_at = now - 6 * 60
        res_normal = await mgr.reclaim_idle_browsers(force_pressure=False, now_ts=now)
        assert res_normal["reclaimed_count"] == 0

        res_pressure = await mgr.reclaim_idle_browsers(force_pressure=True, now_ts=now)
        assert res_pressure["reclaimed_profile_ids"] == [1]
        assert res_pressure["reasons"] == {1: "pressure_idle"}
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_reclaim_min_idle_grace_period_and_touch_by_account(isolated_browser_env):
    """正常水位下刚结束任务的浏览器在冷静期（60s）内不触发 rss_limit/aged，
    touch_activity_by_account 会续期保活；满冷静期或 force_pressure=True 时正常回收。
    """
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 6)
    env.set_cfg("browser_idle_timeout_minutes", 30)
    env.set_cfg("browser_max_rss_mb", 1000)

    async def _run():
        now = 300_000.0
        i_rss = await mgr.launch(_make_profile(1, account_id=501))
        i_aged = await mgr.launch(_make_profile(2, account_id=502))

        # 刚结束登录仅空闲 15s：即使 RSS 超限或任务数老化，正常水位也不得立即误杀
        i_rss.created_at = now - 30
        i_rss.last_active_at = now - 15
        env.rss_by_pid[i_rss.pid] = 1500 * MIB

        i_aged.created_at = now - BROWSER_AGED_MAX_LIFETIME_SECONDS - 10
        i_aged.last_active_at = now - 15
        i_aged.task_count = BROWSER_AGED_MAX_TASKS + 1

        res_grace = await mgr.reclaim_idle_browsers(force_pressure=False, now_ts=now)
        assert res_grace["reclaimed_count"] == 0
        assert set(mgr.get_running_ids()) == {1, 2}

        # touch_activity_by_account 刷新活跃时间（如用户打开/保存付款资料弹窗）
        assert mgr.touch_activity_by_account(501) is True
        assert mgr.touch_activity_by_account(99999) is False
        assert i_rss.last_active_at >= time.time() - 5

        # 将 1 号重新拨回空闲满冷静期，2 号保持空闲仅 20s
        i_rss.last_active_at = now - BROWSER_RECLAIM_MIN_IDLE_SECONDS - 5
        i_aged.last_active_at = now - 20
        res_after_grace = await mgr.reclaim_idle_browsers(force_pressure=False, now_ts=now)
        assert res_after_grace["reclaimed_profile_ids"] == [1]
        assert res_after_grace["reasons"] == {1: "rss_limit"}
        assert mgr.get_running_ids() == [2]

        # 内存高压（force_pressure=True）时跳过冷静期立即回收 2 号保命
        res_pressure = await mgr.reclaim_idle_browsers(force_pressure=True, now_ts=now)
        assert res_pressure["reclaimed_profile_ids"] == [2]
        assert res_pressure["reasons"] == {2: "aged"}
        assert mgr.get_running_ids() == []

    asyncio.run(_run())


def test_browser_manager_stop_falls_back_to_terminate_process_tree_when_quit_hangs(
    isolated_browser_env,
    monkeypatch: pytest.MonkeyPatch,
):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    unblock_quit = threading.Event()
    terminated_calls: list[int] = []

    def fake_terminate_tree(pid: int | None) -> dict[str, list[int]]:
        assert pid is not None
        terminated_calls.append(pid)
        env.alive_pids.discard(pid)
        return {"terminated_pids": [pid], "killed_pids": [pid], "remaining_pids": []}

    monkeypatch.setattr(BrowserManager, "_terminate_process_tree", staticmethod(fake_terminate_tree))

    async def _run():
        inst = await mgr.launch(_make_profile(1, account_id=101))
        # 模拟 page.quit() 阻塞挂死，直到超时后才由测试收尾释放线程
        inst.page.quit_hook = lambda _p: unblock_quit.wait(timeout=5.0)
        port = inst.port
        pid = inst.pid

        try:
            await mgr.stop(1, auto_clean=False)
        finally:
            unblock_quit.set()

        assert terminated_calls == [pid]
        assert not mgr.is_running(1)
        assert port not in mgr._allocated_ports

    asyncio.run(_run())


def test_browser_manager_concurrent_port_allocation_and_release_no_collision(monkeypatch: pytest.MonkeyPatch):
    mgr = BrowserManager()
    # 屏蔽系统端口占用差异，专注压测多线程分配/释放锁竞争
    monkeypatch.setattr(BrowserManager, "_is_port_available", staticmethod(lambda _port: True))

    worker_count = 16
    for _round in range(5):
        barrier = threading.Barrier(worker_count)

        def _alloc() -> int:
            barrier.wait()
            return mgr._allocate_port()

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            ports = list(pool.map(lambda _: _alloc(), range(worker_count)))

        assert len(set(ports)) == worker_count
        assert all(BROWSER_PORT_MIN <= p <= BROWSER_PORT_MAX for p in ports)

        release_barrier = threading.Barrier(worker_count)

        def _rel(port: int) -> None:
            release_barrier.wait()
            mgr._release_port(port)

        with ThreadPoolExecutor(max_workers=worker_count) as pool:
            list(pool.map(_rel, ports))

        assert mgr._allocated_ports == set()


def test_browser_manager_get_pool_summary(isolated_browser_env):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 4)
    env.memory_box["snapshot"] = _make_memory_snapshot(used_mb=2048, limit_mb=4096)

    async def _run():
        i1 = await mgr.launch(_make_profile(1, account_id=101))
        i2 = await mgr.launch(_make_profile(2, account_id=102))
        i3 = await mgr.launch(_make_profile(3, account_id=103))
        i4 = await mgr.launch(_make_profile(4, account_id=104))

        mgr.acquire_activity(1)
        mgr.mark_waiting_manual(2, "短信验证")
        # 模拟 4 号已死（应被 get_pool_summary 自动清理，不计入运行数）
        env.alive_pids.discard(i4.pid)

        env.rss_by_pid[i1.pid] = 512 * MIB
        env.rss_by_pid[i2.pid] = 256 * MIB
        env.rss_by_pid[i3.pid] = 128 * MIB

        summary = mgr.get_pool_summary()
        assert summary["running_count"] == 3
        assert summary["launching_count"] == 0
        assert summary["max_concurrent"] == 4
        assert summary["busy_count"] == 1
        assert summary["waiting_manual_count"] == 1
        assert summary["idle_count"] == 1
        assert summary["memory"]["used_mb"] == 2048.0
        assert summary["memory"]["limit_mb"] == 4096.0
        assert summary["memory"]["pressure_level"] == "normal"

        by_pid = {item["profile_id"]: item for item in summary["instances"]}
        assert set(by_pid.keys()) == {1, 2, 3}
        assert by_pid[1]["state"] == "busy"
        assert by_pid[1]["rss_mb"] == 512.0
        assert by_pid[1]["task_count"] == 1
        assert by_pid[2]["state"] == "waiting_manual"
        assert by_pid[2]["manual_reason"] == "短信验证"
        assert by_pid[3]["state"] == "idle"
        assert by_pid[3]["rss_mb"] == 128.0
        await mgr.stop_all()

    asyncio.run(_run())


def test_browser_manager_launch_sets_oom_adj_and_cleans_up_on_webpage_error(
    isolated_browser_env,
    monkeypatch: pytest.MonkeyPatch,
):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager

    async def _run():
        inst = await mgr.launch(_make_profile(1, account_id=101))
        assert (inst.pid, CHROMIUM_OOM_SCORE_ADJ) in env.oom_calls
        await mgr.stop(1, auto_clean=False)

        def failing_webpage(chromium_options=None):
            raise RuntimeError("chromium crashed on startup")

        monkeypatch.setattr(browser_mod, "WebPage", failing_webpage)
        with pytest.raises(RuntimeError, match="chromium crashed"):
            await mgr.launch(_make_profile(2, account_id=102))

        # 启动失败必须释放 _launching_profiles 与预留端口，不能泄漏槽位
        assert mgr._launching_profiles == set()
        assert mgr._allocated_ports == set()
        assert mgr.get_running_ids() == []

    asyncio.run(_run())


# ============================================================
# 3. AutomationJobManager (backend/services/automation/job_manager.py)
# ============================================================


def test_job_manager_dual_slot_isolation_and_dynamic_config(monkeypatch: pytest.MonkeyPatch):
    cfg = {"max_concurrent_browsers": "1"}
    runtime_config.invalidate()
    monkeypatch.setattr(runtime_config, "_read_from_db", lambda k: cfg.get(k, "3"))

    # 验证动作到槽位类型的真实映射
    assert automation_ws._slot_type_for_action(ACTION_FAMILY_DISCOVER) == "http"
    assert automation_ws._slot_type_for_action(ACTION_FAMILY_SHARE_ONE) == "http"
    assert automation_ws._slot_type_for_action(ACTION_LOGIN) == "browser"

    async def _run():
        mgr = jm_mod.AutomationJobManager()  # 不传 browser_limit，动态读 runtime_config
        b1_started = asyncio.Event()
        b1_release = asyncio.Event()
        b2_started = asyncio.Event()
        b2_release = asyncio.Event()
        http_completed: list[str] = []

        async def browser_runner_1(job):
            b1_started.set()
            await b1_release.wait()
            await job.send_json({"type": "result", "success": True, "message": "b1 ok"})

        async def browser_runner_2(job):
            b2_started.set()
            await b2_release.wait()
            await job.send_json({"type": "result", "success": True, "message": "b2 ok"})

        async def http_runner(label: str, job):
            await asyncio.sleep(0.02)
            http_completed.append(label)
            await job.send_json({"type": "result", "success": True, "message": f"{label} ok"})

        job_b1 = mgr.start_job(
            account_id=1,
            action=ACTION_LOGIN,
            op_key="login",
            slot_type="browser",
            runner=browser_runner_1,
        )
        await asyncio.wait_for(b1_started.wait(), timeout=1.0)
        assert job_b1.status == "running"

        # 浏览器槽位已满 (1/1)，第 2 个浏览器任务进入 queued
        job_b2 = mgr.start_job(
            account_id=2,
            action=ACTION_LOGIN,
            op_key="login",
            slot_type="browser",
            runner=browser_runner_2,
        )
        await asyncio.sleep(0.05)
        assert job_b2.status == "queued"
        assert not b2_started.is_set()

        # 同时提交两个 HTTP 任务（family-discover / family-share-one），不受浏览器满槽阻塞
        job_h1 = mgr.start_job(
            account_id=3,
            action=ACTION_FAMILY_DISCOVER,
            op_key="discover",
            slot_type=automation_ws._slot_type_for_action(ACTION_FAMILY_DISCOVER),
            runner=lambda j: http_runner("discover", j),
        )
        job_h2 = mgr.start_job(
            account_id=4,
            action=ACTION_FAMILY_SHARE_ONE,
            op_key="share-one",
            slot_type=automation_ws._slot_type_for_action(ACTION_FAMILY_SHARE_ONE),
            runner=lambda j: http_runner("share-one", j),
        )
        await asyncio.wait_for(asyncio.gather(job_h1._task, job_h2._task), timeout=1.0)
        assert job_h1.status == "completed"
        assert job_h2.status == "completed"
        assert set(http_completed) == {"discover", "share-one"}
        # HTTP 完成后，b2 仍在排队（b1 尚未释放）
        assert job_b2.status == "queued"

        # 释放 b1 -> b2 自动从 queued 流转到 running 再到 completed
        b1_release.set()
        await asyncio.wait_for(job_b1._task, timeout=1.0)
        assert job_b1.status == "completed"

        await asyncio.wait_for(b2_started.wait(), timeout=1.0)
        assert job_b2.status == "running"
        step_names = [s.get("name") for s in job_b2.steps]
        assert "任务排队中" in step_names
        assert "开始执行" in step_names

        b2_release.set()
        await asyncio.wait_for(job_b2._task, timeout=1.0)
        assert job_b2.status == "completed"
        await mgr.shutdown()

    try:
        asyncio.run(_run())
    finally:
        runtime_config.invalidate()


def test_job_manager_respects_runtime_config_browser_limit_increase(monkeypatch: pytest.MonkeyPatch):
    cfg = {"max_concurrent_browsers": "1"}
    runtime_config.invalidate()
    monkeypatch.setattr(runtime_config, "_read_from_db", lambda k: cfg.get(k, "3"))

    async def _run():
        mgr = jm_mod.AutomationJobManager()
        gate = asyncio.Event()
        j1_started = asyncio.Event()
        j2_started = asyncio.Event()

        async def r1(job):
            j1_started.set()
            await gate.wait()
            await job.send_json({"type": "result", "success": True, "message": "ok"})

        async def r2(job):
            j2_started.set()
            await gate.wait()
            await job.send_json({"type": "result", "success": True, "message": "ok"})

        j1 = mgr.start_job(account_id=1, action="login", op_key="login", slot_type="browser", runner=r1)
        await asyncio.wait_for(j1_started.wait(), timeout=1.0)

        # 调高运行期并发上限到 2 后，新提交的任务立即获得第 2 个槽位，无需等待 j1 结束
        cfg["max_concurrent_browsers"] = "2"
        runtime_config.invalidate("max_concurrent_browsers")
        j2 = mgr.start_job(account_id=2, action="login", op_key="login", slot_type="browser", runner=r2)
        await asyncio.wait_for(j2_started.wait(), timeout=1.0)
        assert j1.status == "running"
        assert j2.status == "running"

        gate.set()
        await asyncio.wait_for(asyncio.gather(j1._task, j2._task), timeout=1.0)
        assert j1.status == "completed"
        assert j2.status == "completed"

    try:
        asyncio.run(_run())
    finally:
        runtime_config.invalidate()


def test_job_manager_zero_means_unlimited_browser_slots(monkeypatch: pytest.MonkeyPatch):
    cfg = {"max_concurrent_browsers": "0"}
    runtime_config.invalidate()
    monkeypatch.setattr(runtime_config, "_read_from_db", lambda k: cfg.get(k, "0"))

    async def _run():
        mgr = jm_mod.AutomationJobManager()
        gate = asyncio.Event()
        started = [asyncio.Event() for _ in range(15)]

        def make_runner(index: int):
            async def runner(job):
                started[index].set()
                await gate.wait()
                await job.send_json({"type": "result", "success": True, "message": "ok"})

            return runner

        jobs = [
            mgr.start_job(
                account_id=index + 1,
                action="login",
                op_key="login",
                slot_type="browser",
                runner=make_runner(index),
            )
            for index in range(15)
        ]
        await asyncio.wait_for(
            asyncio.gather(*(event.wait() for event in started)),
            timeout=1.0,
        )
        assert all(job.status == "running" for job in jobs)

        gate.set()
        await asyncio.wait_for(
            asyncio.gather(*(job._task for job in jobs)),
            timeout=1.0,
        )
        assert all(job.status == "completed" for job in jobs)

    try:
        asyncio.run(_run())
    finally:
        runtime_config.invalidate()


def test_job_manager_cancel_queued_job_immediately_without_starting_runner():
    async def _run():
        mgr = jm_mod.AutomationJobManager(browser_limit=1)
        b1_started = asyncio.Event()
        b1_release = asyncio.Event()
        b2_runner_called = False
        b3_runner_called = False

        async def runner_1(job):
            b1_started.set()
            await b1_release.wait()
            await job.send_json({"type": "result", "success": True, "message": "done"})

        async def runner_2(job):
            nonlocal b2_runner_called
            b2_runner_called = True
            await job.send_json({"type": "result", "success": True, "message": "should not run"})

        async def runner_3(job):
            nonlocal b3_runner_called
            b3_runner_called = True
            await job.send_json({"type": "result", "success": True, "message": "b3 ok"})

        job1 = mgr.start_job(account_id=1, action="login", op_key="login", slot_type="browser", runner=runner_1)
        await asyncio.wait_for(b1_started.wait(), timeout=1.0)

        job2 = mgr.start_job(account_id=2, action="login", op_key="login", slot_type="browser", runner=runner_2)
        await asyncio.sleep(0.03)
        assert job2.status == "queued"

        t0 = time.monotonic()
        cancelled = await mgr.cancel(2)
        assert cancelled is True
        await asyncio.wait_for(job2._task, timeout=0.8)
        assert time.monotonic() - t0 < 0.8
        assert job2.status == "cancelled"
        assert b2_runner_called is False

        # 槽位计数不受取消排队任务影响：释放 job1 后 job3 立即执行
        b1_release.set()
        await asyncio.wait_for(job1._task, timeout=1.0)
        job3 = mgr.start_job(account_id=3, action="login", op_key="login", slot_type="browser", runner=runner_3)
        await asyncio.wait_for(job3._task, timeout=1.0)
        assert job3.status == "completed"
        assert b3_runner_called is True

    asyncio.run(_run())


# ============================================================
# 4. swap.py 主号浏览器提前释放（防单任务占 2 槽死锁）
# ============================================================


class _RecordingWS:
    def __init__(self) -> None:
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.messages.append(dict(payload))


def test_swap_closes_auto_launched_main_browser_before_launching_sub_browser(
    isolated_browser_env,
    monkeypatch: pytest.MonkeyPatch,
):
    """max_concurrent_browsers=1 下自动拉起主号换号：必须先保存主号 Cookies 并关闭主号，再启动子号浏览器。"""
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 1)

    events: list[tuple[Any, ...]] = []
    max_concurrent_seen = {"peak": 0}

    main_bp = _make_profile(10, account_id=100, email="main@gmail.com")
    sub_bp = _make_profile(20, account_id=200, email="newsub@gmail.com")

    orig_launch = mgr.launch
    orig_stop = mgr.stop

    async def tracked_launch(profile, **kwargs):
        pid = profile.id if isinstance(profile, BrowserProfile) else profile
        events.append(("launch_begin", pid))
        inst = await orig_launch(profile, **kwargs)
        max_concurrent_seen["peak"] = max(max_concurrent_seen["peak"], len(mgr._instances))
        events.append(("launch_done", pid))
        return inst

    async def tracked_stop(profile_id, **kwargs):
        events.append(("stop", profile_id))
        await orig_stop(profile_id, auto_clean=False)

    monkeypatch.setattr(mgr, "launch", tracked_launch)
    monkeypatch.setattr(mgr, "stop", tracked_stop)
    monkeypatch.setattr(swap_mod, "browser_manager", mgr)
    monkeypatch.setattr(swap_mod, "_swap_ensure_browser_profile", lambda account_id: main_bp)

    async def fake_remove(profile_id, email, password, totp_secret, on_step=None, cancel_token=None):
        events.append(("remove", profile_id, email))
        return AutomationResult(True, "removed")

    async def fake_invite(profile_id, email, on_step=None, cancel_token=None):
        events.append(("invite", profile_id, email))
        return AutomationResult(True, "invited")

    def fake_save_cookies(account_id: int, profile_id: int) -> None:
        events.append(("save_cookies", account_id, profile_id))

    monkeypatch.setattr(swap_mod, "run_remove_family_member", fake_remove)
    monkeypatch.setattr(swap_mod, "run_send_family_invite", fake_invite)
    monkeypatch.setattr(swap_mod, "save_browser_cookies", fake_save_cookies)
    monkeypatch.setattr(swap_mod, "sync_group_after_action", lambda *args, **kwargs: None)

    monkeypatch.setattr(
        swap_mod,
        "_swap_batch_load_sub_accounts",
        lambda emails: {
            "newsub@gmail.com": {
                "id": 200,
                "password": "subpw",
                "totp_secret": "",
                "recovery_email": "",
                "cookies_json": "",
                "notes": "",
                "profile_id": 20,
            }
        },
    )

    # 仅给 _swap_phase_login_and_accept 里加载 sub BrowserProfile 和读取 sub cookies 提供隔离内存 DB
    engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)
    with session_factory() as db:
        sub_acct = Account(id=200, email="newsub@gmail.com", password="subpw", cookies_json='{"SID":"ok"}')
        db.add(sub_acct)
        db.add(BrowserProfile(id=20, name="newsub@gmail.com", account_id=200))
        db.commit()

    @contextlib.contextmanager
    def fake_db_session():
        with session_factory() as s:
            yield s
            s.commit()

    monkeypatch.setattr(swap_mod, "get_db_session", fake_db_session)

    async def fake_sub_login(profile_id, email, password, totp, recovery, vurl, on_step=None, cancel_token=None):
        events.append(("sub_login", profile_id, email))
        return AutomationResult(True, "sub login ok")

    monkeypatch.setattr(swap_mod, "run_auto_login", fake_sub_login)

    class _FakeFamilyAPI:
        def __init__(self, cookies):
            self.cookies = cookies

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def accept_invite(self):
            events.append(("accept_invite",))
            return {"success": True}

    import services.family_api as family_api_mod

    monkeypatch.setattr(family_api_mod, "FamilyAPI", _FakeFamilyAPI)
    monkeypatch.setattr(
        swap_mod,
        "_swap_load_main_for_discover",
        lambda account_id: {
            "cookies_json": '{"SID":"main"}',
            "email": "main@gmail.com",
            "password": "pw",
            "totp_secret": "",
            "recovery_email": "",
        },
    )
    async def fake_discover_family(*args, **kwargs):
        return SimpleNamespace(
            success=True,
            members=[{"email": "newsub@gmail.com", "role": "member"}],
            subscription_status="ultra",
            subscription_expiry="",
            message="ok",
        )

    monkeypatch.setattr(swap_mod, "run_discover_family", fake_discover_family)
    monkeypatch.setattr(swap_mod, "sync_group_from_discover", lambda *args, **kwargs: None)
    monkeypatch.setattr(swap_mod, "save_subscription_status", lambda *args, **kwargs: None)

    ws = _RecordingWS()

    async def _run():
        ok = await swap_mod.handle_family_swap(
            ws=ws,  # type: ignore[arg-type]
            msg_queue=queue.Queue(),
            cancel_token=CancellationToken(),
            profile_id=None,
            account_id=100,
            password="pw",
            totp_secret="",
            remove_emails=["old@gmail.com"],
            specific_emails=["newsub@gmail.com"],
        )
        assert ok is True

    try:
        asyncio.run(_run())
    finally:
        engine.dispose()

    # 核心断言：在 1 槽位限制下无死锁完成，且严格按 保存主号 cookies -> 关闭主号 -> 启动子号 的顺序执行
    assert max_concurrent_seen["peak"] == 1
    assert mgr.get_running_ids() == []

    idx_save_main = events.index(("save_cookies", 100, 10))
    idx_stop_main = events.index(("stop", 10))
    idx_launch_sub = events.index(("launch_begin", sub_bp.id))
    assert idx_save_main < idx_stop_main < idx_launch_sub

    results = [m for m in ws.messages if m.get("type") == "result"]
    assert len(results) == 1
    assert results[0]["success"] is True


def test_swap_empty_family_early_return_does_not_launch_or_leak_browser(
    isolated_browser_env,
    monkeypatch: pytest.MonkeyPatch,
):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    launched = {"called": False}

    async def fail_if_launched(*args, **kwargs):
        launched["called"] = True
        raise AssertionError("没有可替换子号时不应启动浏览器")

    monkeypatch.setattr(mgr, "launch", fail_if_launched)
    monkeypatch.setattr(swap_mod, "browser_manager", mgr)
    monkeypatch.setattr(swap_mod, "_swap_resolve_remove_emails", lambda _aid: ([], None))

    ws = _RecordingWS()

    ok = asyncio.run(
        swap_mod.handle_family_swap(
            ws=ws,  # type: ignore[arg-type]
            msg_queue=queue.Queue(),
            cancel_token=CancellationToken(),
            profile_id=None,
            account_id=100,
            password="pw",
            totp_secret="",
            remove_emails=[],
        )
    )
    assert ok is True
    assert launched["called"] is False
    assert ws.messages[-1]["type"] == "result"
    assert ws.messages[-1]["success"] is False


# ============================================================
# 5. storage_maintenance.py
# ============================================================


def test_storage_maintenance_run_browser_reclaim_tick_pressure_escalation(
    isolated_browser_env,
    monkeypatch: pytest.MonkeyPatch,
):
    env = isolated_browser_env
    mgr: BrowserManager = env.manager
    env.set_cfg("max_concurrent_browsers", 4)
    env.set_cfg("browser_idle_timeout_minutes", 10)
    monkeypatch.setattr(maint_mod, "browser_manager", mgr)

    svc = maint_mod.StorageMaintenanceService()

    async def _run():
        now = 500_000.0
        inst = await mgr.launch(_make_profile(1, account_id=101))
        inst.created_at = now - 400
        inst.last_active_at = now - 360  # 空闲 6 分钟（normal 阈值 10 分钟，压力折半阈值 5 分钟）

        # 1) unavailable -> force_pressure=False -> 不回收
        monkeypatch.setattr(maint_mod, "get_memory_snapshot", lambda: _make_memory_snapshot(available=False))
        res_unavail = await svc.run_browser_reclaim_tick(now_ts=now)
        assert res_unavail["reclaimed_count"] == 0
        assert mgr.is_running(1)

        # 2) normal -> force_pressure=False -> 不回收
        monkeypatch.setattr(
            maint_mod,
            "get_memory_snapshot",
            lambda: _make_memory_snapshot(used_mb=2000, limit_mb=4096),  # 48.8% normal
        )
        res_normal = await svc.run_browser_reclaim_tick(now_ts=now)
        assert res_normal["reclaimed_count"] == 0
        assert mgr.is_running(1)

        # 3) elevated (75%) -> force_pressure=True -> 触发折半空闲超时回收
        monkeypatch.setattr(
            maint_mod,
            "get_memory_snapshot",
            lambda: _make_memory_snapshot(used_mb=3072, limit_mb=4096),  # 75.0% elevated
        )
        res_elevated = await svc.run_browser_reclaim_tick(now_ts=now)
        assert res_elevated["reclaimed_profile_ids"] == [1]
        assert res_elevated["reasons"] == {1: "pressure_idle"}
        assert not mgr.is_running(1)

        # 4) 验证 high / critical 同样透传 force_pressure=True
        seen_flags: list[bool] = []

        async def spy_reclaim(*, force_pressure: bool = False, now_ts: float | None = None):
            seen_flags.append(force_pressure)
            return {
                "reclaimed_profile_ids": [],
                "reclaimed_count": 0,
                "reasons": {},
                "pruned_dead": [],
                "trimmed_tabs": 0,
            }

        monkeypatch.setattr(mgr, "reclaim_idle_browsers", spy_reclaim)
        for used_mb in (3520, 3800):  # high (85.9%), critical (92.8%)
            monkeypatch.setattr(
                maint_mod,
                "get_memory_snapshot",
                lambda u=used_mb: _make_memory_snapshot(used_mb=u, limit_mb=4096),
            )
            await svc.run_browser_reclaim_tick(now_ts=now)
        assert seen_flags == [True, True]

    asyncio.run(_run())


# ============================================================
# 6. API Endpoints (settings / browser pool / launch 429 / dashboard)
# ============================================================


@pytest.fixture
def api_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    profiles_dir = tmp_path / "api_profiles"
    profiles_dir.mkdir()
    monkeypatch.setattr(browser_mod, "PROFILES_DIR", profiles_dir)
    monkeypatch.setattr(browser_mod, "POST_STOP_CLEAN_DELAY_SECONDS", 0.0)

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    @contextlib.contextmanager
    def _test_db_session():
        with session_factory() as s:
            try:
                yield s
                s.commit()
            except Exception:
                s.rollback()
                raise

    import models.database as db_mod

    monkeypatch.setattr(db_mod, "get_db_session", _test_db_session)

    # 隔离全局单例状态
    bm = browser_mod.browser_manager
    bm._instances.clear()
    bm._allocated_ports.clear()
    bm._launching_profiles.clear()
    jm_mod.automation_job_manager.clear()
    runtime_config.invalidate()

    app = FastAPI()
    app.include_router(settings_router.router, prefix="/api/v1")
    app.include_router(browser_router.router, prefix="/api/v1")
    app.include_router(dashboard_router.router, prefix="/api/v1")

    def override_get_db():
        with session_factory() as s:
            yield s

    app.dependency_overrides[get_db] = override_get_db
    token = create_access_token({"sub": "tester"})

    try:
        with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
            yield SimpleNamespace(
                client=client,
                session_factory=session_factory,
                browser_manager=bm,
            )
    finally:
        bm._instances.clear()
        bm._allocated_ports.clear()
        bm._launching_profiles.clear()
        jm_mod.automation_job_manager.clear()
        runtime_config.invalidate()
        engine.dispose()


def test_settings_api_reads_updates_and_validates_bounds(api_env):
    client: TestClient = api_env.client

    resp = client.get("/api/v1/settings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["max_concurrent_browsers"] == 0
    assert body["browser_idle_timeout_minutes"] == 10
    assert body["browser_manual_wait_minutes"] == 20
    assert body["browser_max_rss_mb"] == 1200

    # 合法更新：不再把并发数限制在 10 以内
    upd = client.put(
        "/api/v1/settings",
        json={
            "max_concurrent_browsers": 50,
            "browser_idle_timeout_minutes": 0,
            "browser_manual_wait_minutes": 30,
            "browser_max_rss_mb": 2048,
        },
    )
    assert upd.status_code == 200
    updated = upd.json()
    assert updated["max_concurrent_browsers"] == 50
    assert updated["browser_idle_timeout_minutes"] == 0
    assert updated["browser_manual_wait_minutes"] == 30
    assert updated["browser_max_rss_mb"] == 2048

    # 清缓存后从 DB 重读，确认已真实落库
    runtime_config.invalidate()
    reloaded = client.get("/api/v1/settings").json()
    assert reloaded["max_concurrent_browsers"] == 50
    assert reloaded["browser_idle_timeout_minutes"] == 0
    assert reloaded["browser_manual_wait_minutes"] == 30
    assert reloaded["browser_max_rss_mb"] == 2048

    # 越界值全部返回 422
    invalid_payloads = [
        {"max_concurrent_browsers": -1},
        {"browser_idle_timeout_minutes": -1},
        {"browser_idle_timeout_minutes": 121},
        {"browser_manual_wait_minutes": 4},
        {"browser_manual_wait_minutes": 121},
        {"browser_max_rss_mb": -1},
        {"browser_max_rss_mb": 8193},
    ]
    for bad in invalid_payloads:
        bad_resp = client.put("/api/v1/settings", json=bad)
        assert bad_resp.status_code == 422, f"payload {bad} 应被拒绝，实际返回 {bad_resp.status_code}"

    # 0 表示无上限，必须允许保存
    zero_resp = client.put("/api/v1/settings", json={"max_concurrent_browsers": 0})
    assert zero_resp.status_code == 200
    assert zero_resp.json()["max_concurrent_browsers"] == 0


def test_browser_pool_and_reclaim_idle_api_endpoints(api_env, monkeypatch: pytest.MonkeyPatch):
    client: TestClient = api_env.client
    bm: BrowserManager = api_env.browser_manager
    alive = {70_001, 70_002}

    monkeypatch.setattr(BrowserManager, "_process_alive", staticmethod(lambda pid: bool(pid and pid in alive)))
    monkeypatch.setattr(
        browser_mod,
        "get_memory_snapshot",
        lambda: _make_memory_snapshot(used_mb=2400, limit_mb=4096),
    )
    monkeypatch.setattr(
        browser_mod,
        "get_process_tree_rss_bytes",
        lambda pid: 400 * MIB if pid == 70_001 else 300 * MIB,
    )
    monkeypatch.setattr(BrowserManager, "_save_instance_cookies_best_effort", lambda self, inst: True)

    p1 = _FakePage(process_id=70_001, quit_hook=lambda p: alive.discard(p.process_id))
    p2 = _FakePage(process_id=70_002, quit_hook=lambda p: alive.discard(p.process_id))

    now = time.time()
    bm._instances[1] = BrowserInstance(
        profile_id=1,
        page=p1,
        account_id=11,
        pid=70_001,
        state="busy",
        active_ops=1,
        created_at=now - 300,
        last_active_at=now - 300,
        task_count=2,
    )
    bm._instances[2] = BrowserInstance(
        profile_id=2,
        page=p2,
        account_id=12,
        pid=70_002,
        state="idle",
        active_ops=0,
        created_at=now - 900,
        last_active_at=now - 600,  # 空闲 10 分钟，force_pressure 下必被回收
        task_count=1,
    )

    pool_resp = client.get("/api/v1/browser-profiles/pool")
    assert pool_resp.status_code == 200
    pool = pool_resp.json()
    assert pool["running_count"] == 2
    assert pool["busy_count"] == 1
    assert pool["idle_count"] == 1
    assert pool["max_concurrent"] == 0
    assert pool["memory"]["used_mb"] == 2400.0

    reclaim_resp = client.post("/api/v1/browser-profiles/pool/reclaim-idle")
    assert reclaim_resp.status_code == 200
    reclaimed = reclaim_resp.json()
    assert reclaimed["reclaimed_count"] == 1
    assert reclaimed["reclaimed_profile_ids"] == [2]
    assert reclaimed["reasons"] == {"2": "pressure_idle"}
    assert p2.quit_called is True
    assert p1.quit_called is False


def test_launch_browser_api_returns_429_for_pool_full_and_memory_pressure(
    api_env,
    monkeypatch: pytest.MonkeyPatch,
):
    client: TestClient = api_env.client
    bm: BrowserManager = api_env.browser_manager
    alive = {80_001}

    monkeypatch.setattr(BrowserManager, "_process_alive", staticmethod(lambda pid: bool(pid and pid in alive)))

    with api_env.session_factory() as db:
        acct = Account(email="launch-target@gmail.com", password="pw")
        db.add(acct)
        db.flush()
        target_profile = BrowserProfile(name="launch-target", account_id=acct.id)
        db.add(target_profile)
        db.commit()
        target_id = target_profile.id

    # 1) 浏览器并发池满（max_concurrent_browsers=1 且唯一槽位 busy）-> HTTP 429
    client.put("/api/v1/settings", json={"max_concurrent_browsers": 1})
    monkeypatch.setattr(
        browser_mod,
        "get_memory_snapshot",
        lambda: _make_memory_snapshot(used_mb=1024, limit_mb=4096),
    )
    bm._instances[999] = BrowserInstance(
        profile_id=999,
        page=_FakePage(process_id=80_001),
        pid=80_001,
        state="busy",
        active_ops=1,
    )

    resp_full = client.post(f"/api/v1/browser-profiles/{target_id}/launch")
    assert resp_full.status_code == 429
    assert "并发数已达上限" in resp_full.json()["detail"]

    # 2) 容器内存达到临界水位（即便池有空位）-> HTTP 429
    bm._instances.clear()
    client.put("/api/v1/settings", json={"max_concurrent_browsers": 4})
    monkeypatch.setattr(
        browser_mod,
        "get_memory_snapshot",
        lambda: _make_memory_snapshot(used_mb=3900, limit_mb=4096),  # 95.2% critical
    )

    resp_mem = client.post(f"/api/v1/browser-profiles/{target_id}/launch")
    assert resp_mem.status_code == 429
    assert "临界水位" in resp_mem.json()["detail"]


def test_dashboard_api_includes_resources_summary_and_preserves_runtime_summary(
    api_env,
    monkeypatch: pytest.MonkeyPatch,
):
    client: TestClient = api_env.client
    bm: BrowserManager = api_env.browser_manager
    alive = {90_001}

    with api_env.session_factory() as db:
        acct = Account(email="dash-worker@gmail.com", password="pw")
        db.add(acct)
        db.flush()
        bp = BrowserProfile(name="dash-profile", account_id=acct.id)
        db.add(bp)
        db.commit()
        acct_id = acct.id
        profile_id = bp.id

    monkeypatch.setattr(BrowserManager, "_process_alive", staticmethod(lambda pid: bool(pid and pid in alive)))
    monkeypatch.setattr(
        browser_mod,
        "get_memory_snapshot",
        lambda: _make_memory_snapshot(used_mb=3200, limit_mb=4096),  # 78.1% elevated
    )
    monkeypatch.setattr(browser_mod, "get_process_tree_rss_bytes", lambda pid: 640 * MIB if pid == 90_001 else 0)

    now = time.time()
    bm._instances[profile_id] = BrowserInstance(
        profile_id=profile_id,
        page=_FakePage(process_id=90_001),
        account_id=acct_id,
        pid=90_001,
        state="waiting_manual",
        active_ops=0,
        created_at=now - 120,
        last_active_at=now - 45,
        manual_since=now - 45,
        manual_reason="等待手机确认",
        task_count=3,
    )

    # 模拟 1 个 running 任务 + 1 个 queued 任务
    monkeypatch.setattr(
        dashboard_router.automation_job_manager,
        "list_jobs",
        lambda: [
            {
                "job_id": "job-running",
                "account_id": acct_id,
                "action": "login",
                "op_key": "login",
                "slot_type": "browser",
                "status": "running",
                "steps": [{"name": "输入密码", "status": "running", "message": "提交中"}],
                "result": None,
                "started_at": now - 10,
                "finished_at": None,
            },
            {
                "job_id": "job-queued",
                "account_id": acct_id + 1,
                "action": "login",
                "op_key": "login",
                "slot_type": "browser",
                "status": "queued",
                "steps": [{"name": "任务排队中", "status": "info", "message": "等待槽位"}],
                "result": None,
                "started_at": now - 2,
                "finished_at": None,
            },
        ],
    )

    resp = client.get("/api/v1/dashboard")
    assert resp.status_code == 200
    data = resp.json()

    # 原有 runtime_summary 结构与字段保持完整
    runtime = data["runtime_summary"]
    assert runtime["running_browsers"] == 1
    assert runtime["running_jobs"] == 1
    assert runtime["running_browser_accounts"][0]["email"] == "dash-worker@gmail.com"
    assert len(runtime["recent_jobs"]) == 2

    # 新增 resources_summary 结构完整且聚合了邮箱、实例状态、排队数与内存水位
    resources = data["resources_summary"]
    assert resources["max_concurrent_browsers"] == 0
    assert resources["running_browsers"] == 1
    assert resources["launching_browsers"] == 0
    assert resources["busy_browsers"] == 0
    assert resources["waiting_manual_browsers"] == 1
    assert resources["idle_browsers"] == 0
    assert resources["queued_jobs"] == 1

    assert len(resources["browser_instances"]) == 1
    inst_info = resources["browser_instances"][0]
    assert inst_info["profile_id"] == profile_id
    assert inst_info["account_id"] == acct_id
    assert inst_info["email"] == "dash-worker@gmail.com"
    assert inst_info["state"] == "waiting_manual"
    assert inst_info["rss_mb"] == 640.0
    assert inst_info["task_count"] == 3
    assert inst_info["manual_reason"] == "等待手机确认"

    mem = resources["memory"]
    assert mem["available"] is True
    assert mem["used_mb"] == 3200.0
    assert mem["limit_mb"] == 4096.0
    assert mem["pressure_level"] == "elevated"


def test_batch_managers_treat_zero_concurrency_as_unlimited(monkeypatch: pytest.MonkeyPatch):
    from services.automation import device_signout_batch as signout_batch_mod
    from services.automation import password_batch as password_batch_mod

    class _UnlimitedBrowserManager:
        @staticmethod
        def _get_max_concurrent_browsers() -> int:
            return 0

    monkeypatch.setattr(password_batch_mod, "browser_manager", _UnlimitedBrowserManager())
    monkeypatch.setattr(signout_batch_mod, "browser_manager", _UnlimitedBrowserManager())

    password_manager = password_batch_mod.PasswordBatchManager()
    password_batch = password_batch_mod.PasswordBatchJob(
        batch_id="password-unlimited",
        mode="random_shared",
        password_length=12,
        shared_password="",
        auto_close_browser=True,
        items=[],
    )
    assert password_manager._resolve_batch_concurrency() == 0
    assert password_manager._ensure_semaphore(password_batch) is None

    signout_manager = signout_batch_mod.DeviceSignoutBatchManager()
    signout_batch = signout_batch_mod.DeviceSignoutBatchJob(
        batch_id="signout-unlimited",
        auto_close_browser=True,
        items=[],
    )
    assert signout_manager._resolve_batch_concurrency() == 0
    assert signout_manager._ensure_semaphore(signout_batch) is None
