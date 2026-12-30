"""macOS 隐藏有头 Chrome 启动器测试。"""
from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from services import desktop_browser_launcher as launcher


def test_resolve_app_bundle_walks_up_to_app_root(tmp_path):
    binary = tmp_path / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome"
    assert launcher.resolve_app_bundle(binary) == tmp_path / "Google Chrome.app"
    assert launcher.resolve_app_bundle(tmp_path / "plain-binary") is None


def test_find_browser_process_ids_escapes_profile_path(monkeypatch):
    calls: list[list[str]] = []

    def fake_run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "123\n456\nnot-a-pid\n", "")

    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    pids = launcher.find_browser_process_ids("/tmp/profile.[1]+x")

    assert pids == [123, 456]
    assert calls[0][:2] == ["pgrep", "-f"]
    assert calls[0][2] == r"/tmp/profile\.\[1\]\+x"


def test_hide_macos_browser_processes_parses_ns_running_application_state(monkeypatch):
    seen: list[list[str]] = []

    def fake_run(command, **kwargs):
        seen.append(command)
        return subprocess.CompletedProcess(
            command,
            0,
            '[{"pid":123,"hidden":true,"active":false}]',
            "",
        )

    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(launcher.subprocess, "run", fake_run)

    assert launcher.hide_macos_browser_processes([123]) == [
        {"pid": 123, "hidden": True, "active": False}
    ]
    assert seen[0][:3] == ["osascript", "-l", "JavaScript"]
    assert "NSRunningApplication" in seen[0][-1]
    assert "performSelector('hide')" in seen[0][-1]


def test_launch_hidden_headed_browser_uses_background_headed_app_and_hides(monkeypatch, tmp_path):
    app = tmp_path / "Chrome for Testing.app"
    app.mkdir()
    commands: list[list[str]] = []
    options = type(
        "Options",
        (),
        {
            "browser_path": str(app / "Contents" / "MacOS" / "Chrome for Testing"),
            "arguments": ["--lang=en-US", "--remote-debugging-port=9999"],
            "user_data_path": str(tmp_path / "profile"),
        },
    )()

    def fake_run(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(launcher.platform_paths, "desktop_enabled", lambda: True)
    monkeypatch.setattr(launcher.subprocess, "run", fake_run)
    monkeypatch.setattr(launcher, "_wait_for_debug_port", lambda *args, **kwargs: True)
    monkeypatch.setattr(launcher, "find_browser_process_ids", lambda *_: [111, 112])
    monkeypatch.setattr(
        launcher,
        "hide_macos_browser_processes",
        lambda *_: [{"pid": 111, "hidden": True, "active": False}],
    )

    assert launcher.launch_hidden_headed_browser(options, 9222) is True

    command = commands[0]
    assert command[:7] == [
        "open",
        "-g",
        "-j",
        "-n",
        "-a",
        str(app),
        "--args",
    ]
    assert "--remote-debugging-port=9222" in command
    assert "--remote-debugging-port=9999" not in command
    assert not any("--headless" in arg for arg in command)


def test_launch_cleans_up_when_window_cannot_be_hidden(monkeypatch, tmp_path):
    app = tmp_path / "Chrome.app"
    app.mkdir()
    cleanup: list[Path] = []
    options = type(
        "Options",
        (),
        {
            "browser_path": str(app / "Contents" / "MacOS" / "Chrome"),
            "arguments": [],
            "user_data_path": str(tmp_path / "profile"),
        },
    )()

    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(launcher.platform_paths, "desktop_enabled", lambda: True)
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(launcher, "_wait_for_debug_port", lambda *args, **kwargs: True)
    monkeypatch.setattr(launcher, "find_browser_process_ids", lambda *_: [111])
    monkeypatch.setattr(launcher, "hide_macos_browser_processes", lambda *_: [])
    monkeypatch.setattr(launcher, "terminate_browser_processes", cleanup.append)
    monkeypatch.setattr(launcher.time, "sleep", lambda *_: None)

    with pytest.raises(RuntimeError, match="未能隐藏"):
        launcher.launch_hidden_headed_browser(options, 9222)
    assert cleanup == [options.user_data_path]


def test_ensure_hidden_is_noop_outside_macos(monkeypatch):
    monkeypatch.setattr(launcher.sys, "platform", "linux")
    assert launcher.ensure_hidden_browser("/tmp/profile") is False


def test_launch_retries_hide_until_chromium_kernel_reports_hidden(monkeypatch, tmp_path):
    """fingerprint-chromium 的 hide 生效有延迟：同一 JXA 进程读到旧值，需要多次确认。"""
    app = tmp_path / "Chromium.app"
    app.mkdir()
    options = type(
        "Options",
        (),
        {
            "browser_path": str(app / "Contents" / "MacOS" / "Chromium"),
            "arguments": [],
            "user_data_path": str(tmp_path / "profile"),
        },
    )()
    hide_results = iter(
        [
            [{"pid": 111, "hidden": False, "active": False}],
            [{"pid": 111, "hidden": False, "active": False}],
            [{"pid": 111, "hidden": True, "active": False}],
        ]
    )
    hide_calls: list[int] = []

    def fake_hide(pids):
        hide_calls.append(1)
        return next(hide_results)

    monkeypatch.setattr(launcher.sys, "platform", "darwin")
    monkeypatch.setattr(launcher.platform_paths, "desktop_enabled", lambda: True)
    monkeypatch.setattr(
        launcher.subprocess,
        "run",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0, "", ""),
    )
    monkeypatch.setattr(launcher, "_wait_for_debug_port", lambda *args, **kwargs: True)
    monkeypatch.setattr(launcher, "find_browser_process_ids", lambda *_: [111])
    monkeypatch.setattr(launcher, "hide_macos_browser_processes", fake_hide)
    monkeypatch.setattr(launcher.time, "sleep", lambda *_: None)

    assert launcher.launch_hidden_headed_browser(options, 9222) is True
    assert len(hide_calls) == 3
