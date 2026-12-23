"""容器内存水位线与 Chromium 进程树资源管理（零额外依赖）。

职责：
1. 读取 cgroup v2 / v1 或 /proc/meminfo 真实内存压力（扣除可回收 inactive_file 页缓存，避免 Chromium 磁盘缓存导致误报）
2. 枚举 Chromium 进程树（主进程 + renderer + GPU/SwiftShader + utility），计算进程树总 RSS
3. 对 Chromium 进程树调高 oom_score_adj（+500），确保极端 OOM 时优先牺牲浏览器子进程而保住 uvicorn 与 noVNC
4. 进程树强制回收（SIGTERM → 等待 → SIGKILL），避免 page.quit() 超时留下孤儿 Chromium
"""
from __future__ import annotations

import logging
import os
import signal
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

logger = logging.getLogger(__name__)

PressureLevel = Literal["normal", "elevated", "high", "critical"]

DEFAULT_CGROUP_ROOT = Path("/sys/fs/cgroup")
DEFAULT_PROC_ROOT = Path("/proc")

# cgroup v1 无上限时常见超大值阈值（>= 1 PiB 视为未设置容器硬限额）
_UNLIMITED_THRESHOLD_BYTES = 1 << 50

WATERMARK_ELEVATED_PCT = 70.0
WATERMARK_HIGH_PCT = 85.0
WATERMARK_CRITICAL_PCT = 90.0

# Chromium 子进程默认 OOM 调整分（Linux 允许非 root 进程对自身子进程调高正向分值）
CHROMIUM_OOM_SCORE_ADJ = 500


@dataclass(frozen=True)
class MemorySnapshot:
    """容器/宿主机内存水位快照。"""

    available: bool
    source: str
    used_bytes: int
    raw_used_bytes: int
    inactive_file_bytes: int
    limit_bytes: int
    available_bytes: int
    usage_percent: float
    pressure_level: PressureLevel

    def to_dict(self) -> dict[str, Any]:
        mb = 1024 * 1024
        return {
            "available": self.available,
            "source": self.source,
            "used_bytes": self.used_bytes,
            "raw_used_bytes": self.raw_used_bytes,
            "inactive_file_bytes": self.inactive_file_bytes,
            "limit_bytes": self.limit_bytes,
            "available_bytes": self.available_bytes,
            "used_mb": round(self.used_bytes / mb, 1) if self.available else 0.0,
            "raw_used_mb": round(self.raw_used_bytes / mb, 1) if self.available else 0.0,
            "limit_mb": round(self.limit_bytes / mb, 1) if self.available else 0.0,
            "available_mb": round(self.available_bytes / mb, 1) if self.available else 0.0,
            "usage_percent": self.usage_percent,
            "pressure_level": self.pressure_level,
        }


def _classify_pressure(usage_percent: float) -> PressureLevel:
    if usage_percent >= WATERMARK_CRITICAL_PCT:
        return "critical"
    if usage_percent >= WATERMARK_HIGH_PCT:
        return "high"
    if usage_percent >= WATERMARK_ELEVATED_PCT:
        return "elevated"
    return "normal"


def _read_int_file(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return None
    if not text or text.lower() == "max":
        return None
    try:
        val = int(text)
        return val if val >= 0 else None
    except ValueError:
        return None


def _read_kv_int_file(path: Path) -> dict[str, int]:
    result: dict[str, int] = {}
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                result[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return result


def _read_proc_meminfo(proc_root: Path) -> tuple[int, int] | None:
    """读取 /proc/meminfo，返回 (limit_bytes, available_bytes)。"""
    meminfo_path = proc_root / "meminfo"
    try:
        text = meminfo_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    values_kb: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        tokens = rest.strip().split()
        if not tokens:
            continue
        try:
            values_kb[key.strip()] = int(tokens[0])
        except ValueError:
            continue
    total_kb = values_kb.get("MemTotal")
    if not total_kb or total_kb <= 0:
        return None
    avail_kb = values_kb.get("MemAvailable")
    if avail_kb is None:
        avail_kb = (
            values_kb.get("MemFree", 0)
            + values_kb.get("Buffers", 0)
            + values_kb.get("Cached", 0)
        )
    total_bytes = total_kb * 1024
    avail_bytes = max(0, min(total_bytes, avail_kb * 1024))
    return total_bytes, avail_bytes


def get_memory_snapshot(
    *,
    cgroup_root: Path = DEFAULT_CGROUP_ROOT,
    proc_root: Path = DEFAULT_PROC_ROOT,
) -> MemorySnapshot:
    """读取当前容器/宿主内存水位（扣除 inactive_file 可回收页缓存）。"""
    # 1. cgroup v2
    v2_current_path = cgroup_root / "memory.current"
    v2_max_path = cgroup_root / "memory.max"
    if v2_current_path.exists():
        raw_used = _read_int_file(v2_current_path)
        limit = _read_int_file(v2_max_path)
        if raw_used is not None and limit is not None and 0 < limit < _UNLIMITED_THRESHOLD_BYTES:
            stat = _read_kv_int_file(cgroup_root / "memory.stat")
            inactive_file = max(0, stat.get("inactive_file", 0))
            effective_used = max(0, raw_used - inactive_file)
            available = max(0, limit - effective_used)
            usage_pct = round(min(100.0, (effective_used / limit) * 100.0), 1)
            return MemorySnapshot(
                available=True,
                source="cgroup_v2",
                used_bytes=effective_used,
                raw_used_bytes=raw_used,
                inactive_file_bytes=inactive_file,
                limit_bytes=limit,
                available_bytes=available,
                usage_percent=usage_pct,
                pressure_level=_classify_pressure(usage_pct),
            )

    # 2. cgroup v1
    v1_dir = cgroup_root / "memory"
    v1_usage_path = v1_dir / "memory.usage_in_bytes"
    v1_limit_path = v1_dir / "memory.limit_in_bytes"
    if v1_usage_path.exists():
        raw_used = _read_int_file(v1_usage_path)
        limit = _read_int_file(v1_limit_path)
        if raw_used is not None and limit is not None and 0 < limit < _UNLIMITED_THRESHOLD_BYTES:
            stat = _read_kv_int_file(v1_dir / "memory.stat")
            inactive_file = max(
                0,
                stat.get("total_inactive_file", stat.get("inactive_file", 0)),
            )
            effective_used = max(0, raw_used - inactive_file)
            available = max(0, limit - effective_used)
            usage_pct = round(min(100.0, (effective_used / limit) * 100.0), 1)
            return MemorySnapshot(
                available=True,
                source="cgroup_v1",
                used_bytes=effective_used,
                raw_used_bytes=raw_used,
                inactive_file_bytes=inactive_file,
                limit_bytes=limit,
                available_bytes=available,
                usage_percent=usage_pct,
                pressure_level=_classify_pressure(usage_pct),
            )

    # 3. 回退 /proc/meminfo（容器未设置 memory.max 或非 cgroup Linux 环境）
    meminfo = _read_proc_meminfo(proc_root)
    if meminfo is not None:
        total_bytes, avail_bytes = meminfo
        effective_used = max(0, total_bytes - avail_bytes)
        usage_pct = round(min(100.0, (effective_used / total_bytes) * 100.0), 1)
        return MemorySnapshot(
            available=True,
            source="proc_meminfo",
            used_bytes=effective_used,
            raw_used_bytes=effective_used,
            inactive_file_bytes=0,
            limit_bytes=total_bytes,
            available_bytes=avail_bytes,
            usage_percent=usage_pct,
            pressure_level=_classify_pressure(usage_pct),
        )

    # 4. 非 Linux 环境（如 macOS 本地开发/单测）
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


def _parse_state_and_ppid_from_stat(stat_text: str) -> tuple[str, int | None]:
    """解析 /proc/<pid>/stat 中的状态字符与 PPID（兼容进程名含空格/括号的情况）。"""
    rparen = stat_text.rfind(")")
    if rparen < 0:
        return "", None
    after = stat_text[rparen + 1 :].strip().split()
    # after[0] = state, after[1] = ppid
    if len(after) < 2:
        return "", None
    state = after[0]
    try:
        return state, int(after[1])
    except ValueError:
        return state, None


def _parse_ppid_from_stat(stat_text: str) -> int | None:
    """解析 /proc/<pid>/stat 中的 PPID（兼容进程名含空格/括号的情况）。"""
    _, ppid = _parse_state_and_ppid_from_stat(stat_text)
    return ppid


def is_proc_zombie(pid: int | None, *, proc_root: Path = DEFAULT_PROC_ROOT) -> bool:
    """检查 /proc/<pid>/stat 判断进程是否处于僵尸/已死亡状态（Z/X）。"""
    if not pid or pid <= 0:
        return False
    stat_path = proc_root / str(pid) / "stat"
    try:
        stat_text = stat_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False
    state, _ = _parse_state_and_ppid_from_stat(stat_text)
    return state in ("Z", "X", "x")


def reap_child_pid(pid: int | None) -> bool:
    """非阻塞回收已退出的直接子进程，避免残留 <defunct> 僵尸进程。"""
    if not pid or pid <= 0 or not hasattr(os, "waitpid"):
        return False
    try:
        waited_pid, _ = os.waitpid(pid, os.WNOHANG)
        return waited_pid == pid
    except (ChildProcessError, OSError):
        return False


def list_process_tree_pids(
    root_pid: int | None,
    *,
    proc_root: Path = DEFAULT_PROC_ROOT,
) -> list[int]:
    """返回 root_pid 及其所有后代子进程 PID（包含 root_pid 自身）。"""
    if not root_pid or root_pid <= 0:
        return []
    if not proc_root.is_dir():
        return [root_pid]

    children_by_ppid: dict[int, list[int]] = {}
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return [root_pid]

    for entry in entries:
        name = entry.name
        if not name.isdigit():
            continue
        pid = int(name)
        try:
            stat_text = (entry / "stat").read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        ppid = _parse_ppid_from_stat(stat_text)
        if ppid is not None:
            children_by_ppid.setdefault(ppid, []).append(pid)

    visited: list[int] = []
    seen: set[int] = set()
    stack = [root_pid]
    while stack:
        current = stack.pop()
        if current in seen:
            continue
        seen.add(current)
        visited.append(current)
        for child in children_by_ppid.get(current, ()):
            if child not in seen:
                stack.append(child)
    return visited


def _read_pid_pss_bytes(pid: int, proc_root: Path) -> int | None:
    """优先读取 /proc/<pid>/smaps_rollup 的 Pss（按共享进程数分摊），避免多进程重复计算共享库。"""
    rollup_path = proc_root / str(pid) / "smaps_rollup"
    try:
        text = rollup_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if line.startswith("Pss:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return max(0, int(parts[1]) * 1024)
                except ValueError:
                    return None
    return None


def _read_pid_rss_bytes(pid: int, proc_root: Path) -> int:
    pss = _read_pid_pss_bytes(pid, proc_root)
    if pss is not None:
        return pss
    status_path = proc_root / str(pid) / "status"
    try:
        text = status_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return 0
    for line in text.splitlines():
        if line.startswith("VmRSS:"):
            parts = line.split()
            if len(parts) >= 2:
                try:
                    return max(0, int(parts[1]) * 1024)
                except ValueError:
                    return 0
    return 0


def get_process_tree_rss_bytes(
    root_pid: int | None,
    *,
    proc_root: Path = DEFAULT_PROC_ROOT,
) -> int:
    """统计 root_pid 整棵进程树的实际物理内存占用（字节）。

    优先汇总各进程的 /proc/<pid>/smaps_rollup Pss（避免 Chromium 10+ 子进程
    重复计算同一份二进制/共享库导致虚高 2~3 倍），不可读时回退 VmRSS。
    """
    if not root_pid or root_pid <= 0 or not proc_root.is_dir():
        return 0
    total = 0
    for pid in list_process_tree_pids(root_pid, proc_root=proc_root):
        total += _read_pid_rss_bytes(pid, proc_root)
    return total


def set_process_tree_oom_score_adj(
    root_pid: int | None,
    score_adj: int = CHROMIUM_OOM_SCORE_ADJ,
    *,
    proc_root: Path = DEFAULT_PROC_ROOT,
) -> int:
    """对进程树调高 oom_score_adj（best-effort），返回成功写入的进程数。"""
    if not root_pid or root_pid <= 0 or not proc_root.is_dir():
        return 0
    clamped = max(-1000, min(1000, int(score_adj)))
    adjusted = 0
    for pid in list_process_tree_pids(root_pid, proc_root=proc_root):
        adj_path = proc_root / str(pid) / "oom_score_adj"
        try:
            adj_path.write_text(f"{clamped}\n", encoding="utf-8")
            adjusted += 1
        except OSError:
            continue
    return adjusted


def is_pid_alive(pid: int | None, *, proc_root: Path = DEFAULT_PROC_ROOT) -> bool:
    """检测 PID 是否存活且非僵尸进程（Linux 上 os.kill(zombie, 0) 会误报成功）。"""
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    except OSError:
        return False
    if is_proc_zombie(pid, proc_root=proc_root):
        reap_child_pid(pid)
        return False
    return True


def _is_pid_alive(pid: int, *, proc_root: Path = DEFAULT_PROC_ROOT) -> bool:
    return is_pid_alive(pid, proc_root=proc_root)


def _safe_signal(pid: int, sig: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, sig)
        return True
    except (ProcessLookupError, PermissionError, OSError):
        return False


def terminate_process_tree(
    root_pid: int | None,
    *,
    graceful_timeout: float = 2.5,
    kill_timeout: float = 1.5,
    proc_root: Path = DEFAULT_PROC_ROOT,
) -> dict[str, list[int]]:
    """优雅退出并兜底强杀整棵 Chromium 进程树（SIGTERM → 等待 → SIGKILL）。

    绝不对当前进程或 PID<=1 发送信号。
    """
    if not root_pid or root_pid <= 1:
        return {"terminated_pids": [], "killed_pids": [], "remaining_pids": []}

    current_pid = os.getpid()
    pids = [
        pid
        for pid in list_process_tree_pids(root_pid, proc_root=proc_root)
        if pid > 1 and pid != current_pid
    ]
    if not pids:
        return {"terminated_pids": [], "killed_pids": [], "remaining_pids": []}

    # 先向子进程再向根进程发 SIGTERM，避免子进程短暂过继给 PID 1 后漏杀
    ordered = list(reversed(pids))
    terminated: list[int] = []
    for pid in ordered:
        if _safe_signal(pid, signal.SIGTERM):
            terminated.append(pid)

    deadline = time.monotonic() + max(0.0, graceful_timeout)
    while time.monotonic() < deadline:
        if not any(_is_pid_alive(pid, proc_root=proc_root) for pid in ordered):
            reap_child_pid(root_pid)
            return {"terminated_pids": terminated, "killed_pids": [], "remaining_pids": []}
        time.sleep(0.1)

    # 再次扫描树中可能新 fork 的残留子进程，全部 SIGKILL 兜底
    survivors_set = {pid for pid in ordered if _is_pid_alive(pid, proc_root=proc_root)}
    for pid in list_process_tree_pids(root_pid, proc_root=proc_root):
        if pid > 1 and pid != current_pid and _is_pid_alive(pid, proc_root=proc_root):
            survivors_set.add(pid)

    killed: list[int] = []
    for pid in sorted(survivors_set, reverse=True):
        if _safe_signal(pid, signal.SIGKILL):
            killed.append(pid)

    kill_deadline = time.monotonic() + max(0.0, kill_timeout)
    while time.monotonic() < kill_deadline:
        if not any(_is_pid_alive(pid, proc_root=proc_root) for pid in survivors_set):
            break
        time.sleep(0.1)

    reap_child_pid(root_pid)
    remaining = sorted(pid for pid in survivors_set if _is_pid_alive(pid, proc_root=proc_root))
    return {
        "terminated_pids": terminated,
        "killed_pids": killed,
        "remaining_pids": remaining,
    }
