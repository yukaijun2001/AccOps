"""macOS 桌面端：以真实有头模式启动 Chrome，并在不改变浏览器类型的前提下隐藏应用窗口。"""
from __future__ import annotations

import json
import logging
import os
import re
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import platform_paths

logger = logging.getLogger(__name__)


def resolve_app_bundle(browser_path: str | Path) -> Path | None:
    """从 Chrome 可执行文件反推所属 ``.app``，非 macOS App 结构返回 None。"""
    candidate = Path(browser_path).expanduser()
    for parent in (candidate, *candidate.parents):
        if parent.suffix == ".app":
            return parent
    return None


def find_browser_process_ids(data_dir: str | Path) -> list[int]:
    """按唯一 user-data-dir 定位由当前 profile 启动的 Chrome 进程。"""
    marker = str(data_dir)
    if not marker:
        return []
    try:
        result = subprocess.run(
            ["pgrep", "-f", re.escape(marker)],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    pids: list[int] = []
    for line in result.stdout.splitlines():
        try:
            pid = int(line.strip())
        except ValueError:
            continue
        if pid > 0 and pid not in pids:
            pids.append(pid)
    return pids


def ensure_hidden_browser(data_dir: str | Path) -> bool:
    """把当前 profile 的所有 Chrome 进程重新隐藏；无匹配进程时返回 False。"""
    if sys.platform != "darwin":
        return False
    pids = find_browser_process_ids(data_dir)
    if not pids:
        return False
    states = hide_macos_browser_processes(pids)
    if not any(item.get("hidden") for item in states):
        time.sleep(0.1)
        states = hide_macos_browser_processes(find_browser_process_ids(data_dir))
    return any(item.get("hidden") for item in states)


def terminate_browser_processes(data_dir: str | Path, *, timeout: float = 2.0) -> list[int]:
    """终止绑定当前 profile 的遗留 Chrome 进程，供隐藏启动失败时立即清理。"""
    pids = [
        pid
        for pid in find_browser_process_ids(data_dir)
        if pid not in {os.getpid(), os.getppid()}
    ]
    if not pids:
        return []
    killed: list[int] = []
    for pid in pids:
        try:
            os.kill(pid, signal.SIGTERM)
            killed.append(pid)
        except (OSError, ProcessLookupError):
            continue
    deadline = time.monotonic() + max(0.1, timeout)
    remaining = find_browser_process_ids(data_dir)
    while remaining and time.monotonic() < deadline:
        time.sleep(0.05)
        remaining = find_browser_process_ids(data_dir)
    for pid in remaining:
        try:
            os.kill(pid, signal.SIGKILL)
        except (OSError, ProcessLookupError):
            continue
    return killed


def hide_macos_browser_processes(pids: list[int]) -> list[dict[str, Any]]:
    """通过 NSRunningApplication 隐藏 Chrome 应用并返回隐藏状态。"""
    clean_pids = [int(pid) for pid in pids if isinstance(pid, int) and pid > 0]
    if not clean_pids or sys.platform != "darwin":
        return []
    script = (
        'ObjC.import("AppKit");'
        f"var pids={json.dumps(clean_pids)};"
        "var out=[];"
        "for (var i=0; i<pids.length; i++) {"
        "  try {"
        "    var proc=$.NSRunningApplication.runningApplicationWithProcessIdentifier(pids[i]);"
        "    if (!proc) continue;"
        # JXA 会把无参 selector `hide` 暴露成属性，直接 `proc.hide()` 会报
        # “false is not a function”；通过 performSelector 才能调动 AppKit 方法。
        "    if (!Boolean(proc.hidden)) proc.performSelector('hide');"
        "    delay(0.05);"
        "    out.push({pid:pids[i], hidden:Boolean(proc.hidden), active:Boolean(proc.active)});"
        "  } catch (e) {}"
        "}"
        "JSON.stringify(out);"
    )
    try:
        result = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", script],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("[desktop-browser] 隐藏 Chrome 失败: %s", exc)
        return []
    if result.returncode != 0:
        logger.warning("[desktop-browser] JXA 隐藏 Chrome 返回错误: %s", result.stderr.strip())
        return []
    try:
        payload = json.loads(result.stdout.strip() or "[]")
    except ValueError:
        return []
    return payload if isinstance(payload, list) else []


def _wait_for_debug_port(port: int, timeout: float) -> bool:
    deadline = time.monotonic() + max(0.5, timeout)
    url = f"http://127.0.0.1:{int(port)}/json/version"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=0.5):
                return True
        except Exception:
            time.sleep(0.05)
    return False


def launch_hidden_headed_browser(options, port: int, *, timeout: float = 15.0) -> bool:
    """外部启动有头 Chrome 后隐藏应用，再由 DrissionPage 附着到同一调试端口。

    仅桌面 macOS 生效。返回 True 表示 Chrome 已启动并隐藏；其他环境返回 False，
    调用方继续使用原启动路径。
    """
    if sys.platform != "darwin" or not platform_paths.desktop_enabled():
        return False
    browser_path = str(getattr(options, "browser_path", "") or "")
    app_bundle = resolve_app_bundle(browser_path)
    if app_bundle is None:
        logger.warning("[desktop-browser] 无法从浏览器路径定位 .app: %s", browser_path)
        return False
    user_data_path = getattr(options, "user_data_path", None)

    arguments = [
        arg
        for arg in list(getattr(options, "arguments", []) or [])
        if not str(arg).startswith("--remote-debugging-port=")
    ]
    command = [
        "open",
        "-g",
        "-j",
        "-n",
        "-a",
        str(app_bundle),
        "--args",
        f"--remote-debugging-port={int(port)}",
        *arguments,
        "about:blank",
    ]
    try:
        launched = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("[desktop-browser] open 启动隐藏 Chrome 失败: %s", exc)
        return False
    if launched.returncode != 0:
        logger.warning("[desktop-browser] open 启动隐藏 Chrome 失败: %s", launched.stderr.strip())
        return False
    if not _wait_for_debug_port(port, timeout):
        logger.warning("[desktop-browser] 有头 Chrome 未在 %.1fs 内监听端口 %s", timeout, port)
        terminate_browser_processes(user_data_path)
        return False

    # NSRunningApplication.hidden 在同一段 JXA 进程里读到的是旧值，隐藏结果要重新
    # 起一次 osascript 才看得到；Chromium 内核（fingerprint-chromium）的 hide 生效
    # 有几百毫秒延迟，首次 hide 还可能被窗口创建过程重新掀开，因此轮询重试。
    states: list[dict[str, Any]] = []
    for attempt in range(8):
        pids = find_browser_process_ids(user_data_path) if user_data_path else []
        if not pids:
            states = []
            break
        states = hide_macos_browser_processes(pids)
        if any(item.get("hidden") for item in states):
            break
        if attempt < 7:
            time.sleep(0.2)
    if not any(item.get("hidden") for item in states):
        terminate_browser_processes(user_data_path)
        raise RuntimeError("有头 Chrome 已启动但未能隐藏应用窗口")
    logger.info("[desktop-browser] 已隐藏有头 Chrome: port=%s pids=%s", port, pids)
    return True
