"""macOS 桌面客户端适配：数据目录、同源端口、静态页面与桌面更新边界。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

import config
import platform_paths
from core.spa import SPAStaticFiles
from deps import create_access_token
from routers import environment, update
from services import browser, onboarding
from services.update_status import get_update_status


def test_platform_paths_preserve_legacy_and_isolate_desktop_data(tmp_path, monkeypatch):
    legacy_runtime = tmp_path / "legacy-runtime"
    legacy_profiles = tmp_path / "legacy-profiles"
    legacy_logs = tmp_path / "legacy-logs"

    monkeypatch.delenv("ACCOPS_DATA_DIR", raising=False)
    monkeypatch.delenv("ACCOPS_DESKTOP", raising=False)
    assert platform_paths.data_dir() is None
    assert platform_paths.runtime_dir(legacy_runtime) == legacy_runtime
    assert platform_paths.browser_profiles_dir(legacy_profiles) == legacy_profiles
    assert platform_paths.automation_logs_dir(legacy_logs) == legacy_logs

    monkeypatch.setenv("ACCOPS_DESKTOP", "1")
    desktop_root = Path.home() / "Library" / "Application Support" / "AccOps"
    assert platform_paths.data_dir() == desktop_root
    assert platform_paths.runtime_dir(legacy_runtime) == desktop_root
    assert platform_paths.browser_profiles_dir(legacy_profiles) == desktop_root / "browser-profiles"
    assert platform_paths.automation_logs_dir(legacy_logs) == desktop_root / "automation-logs"

    explicit_root = tmp_path / "explicit-data"
    monkeypatch.setenv("ACCOPS_DATA_DIR", str(explicit_root))
    assert platform_paths.data_dir() == explicit_root
    assert platform_paths.runtime_dir(legacy_runtime) == explicit_root


def test_ensure_private_dir_uses_owner_only_permissions(tmp_path):
    target = tmp_path / "new-data" / "nested"
    assert platform_paths.ensure_private_dir(target) == target
    assert target.is_dir()
    assert (tmp_path / "new-data").stat().st_mode & 0o777 == 0o700
    assert target.stat().st_mode & 0o777 == 0o700


def test_desktop_allows_same_origin_port_while_regular_mode_rejects_it(monkeypatch):
    monkeypatch.setattr(config, "DESKTOP", True)
    desktop = config.Environment(host="127.0.0.1", port=18888, frontend_port=18888)
    assert desktop.port == desktop.frontend_port
    assert desktop.origins == ["http://localhost:18888", "http://127.0.0.1:18888"]

    monkeypatch.setattr(config, "DESKTOP", False)
    with pytest.raises(ValidationError):
        config.Environment(host="127.0.0.1", port=18888, frontend_port=18888)


def test_environment_status_reports_desktop_mode(monkeypatch):
    monkeypatch.setattr(config, "DESKTOP", True)
    assert environment.EnvironmentState().status()["desktop"] is True


def test_desktop_frontend_dist_serves_assets_and_spa_fallback(tmp_path):
    dist = tmp_path / "dist"
    assets = dist / "assets"
    assets.mkdir(parents=True)
    (dist / "index.html").write_text("<!doctype html><div id='root'>AccOps</div>", encoding="utf-8")
    (assets / "app.js").write_text("console.log('accops')", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("DO_NOT_LEAK", encoding="utf-8")

    app = FastAPI()

    @app.get("/api/v1/ping")
    def ping():
        return {"ok": True}

    app.mount("/", SPAStaticFiles(directory=dist, html=True), name="frontend")

    with TestClient(app) as client:
        assert client.get("/").text == "<!doctype html><div id='root'>AccOps</div>"
        assert client.get("/accounts").text == "<!doctype html><div id='root'>AccOps</div>"
        js = client.get("/assets/app.js")
        assert js.status_code == 200 and "javascript" in js.headers["content-type"]
        assert client.get("/api/v1/ping").json() == {"ok": True}
        assert client.get("/api/v1/missing").status_code == 404
        assert client.get("/assets/missing.js").status_code == 404
        assert client.get("/%2e%2e/secret.txt").status_code == 404


def test_desktop_update_is_hidden_and_apply_is_rejected_without_writing(tmp_path, monkeypatch):
    status_path = tmp_path / "update-status.json"
    request_path = tmp_path / "update-requests" / "apply-request.json"
    status_path.write_text(
        """{
          "schema": 1,
          "status": "ok",
          "branch": "main",
          "deployed_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
          "latest_sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
          "checked_at": "2026-12-25T08:00:00Z",
          "last_attempt_at": "2026-12-25T08:00:00Z"
        }""",
        encoding="utf-8",
    )
    monkeypatch.setenv("ACCOPS_UPDATE_STATUS_PATH", str(status_path))
    monkeypatch.setenv("ACCOPS_UPDATE_REQUEST_PATH", str(request_path))
    monkeypatch.setattr(config, "DESKTOP", True)

    status = get_update_status()
    assert status["status"] == "unknown"
    assert status["update_available"] is False

    app = FastAPI()
    app.include_router(update.router, prefix="/api/v1")
    token = create_access_token({"sub": "desktop"})
    response = TestClient(app).post(
        "/api/v1/update/apply",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 409
    assert "桌面客户端" in response.json()["detail"]
    assert not request_path.exists()


def test_configured_chromium_binary_is_preferred(tmp_path, monkeypatch):
    bundled = tmp_path / "bundled-chrome"
    system = tmp_path / "system-chrome"
    bundled.write_text("", encoding="utf-8")
    system.write_text("", encoding="utf-8")
    monkeypatch.setenv("ACCOPS_CHROMIUM_BINARY", str(bundled))
    monkeypatch.setenv("CHROME_PATH", str(system))

    assert onboarding.find_chromium_binary() == str(bundled)
    options = browser.build_chromium_options(
        45003,
        tmp_path / "profile",
        SimpleNamespace(
            language="en-US",
            user_agent="",
            webrtc_disabled=True,
            screen_width=1280,
            screen_height=800,
        ),
        headless=False,
        in_docker=False,
    )
    assert options.browser_path == str(bundled)


def test_macos_window_helpers_validate_real_foreground(monkeypatch):
    import subprocess

    def fake_run(command, **kwargs):
        script = command[-1]
        if "activateWithOptions" in script:
            return subprocess.CompletedProcess(command, 0, '{"ok":true,"frontmost":321}', "")
        return subprocess.CompletedProcess(command, 0, '{"pid":321}', "")

    monkeypatch.setattr(browser.subprocess, "run", fake_run)
    assert browser.BrowserManager._macos_frontmost_pid() == 321
    assert browser.BrowserManager._macos_activate_pid(321) is True

    def denied(command, **kwargs):
        return subprocess.CompletedProcess(command, 0, '{"ok":false,"frontmost":999}', "")

    monkeypatch.setattr(browser.subprocess, "run", denied)
    assert browser.BrowserManager._macos_activate_pid(321) is False


def test_macos_focus_does_not_report_cdp_success_when_native_activation_fails(monkeypatch):
    events: list[str] = []

    class _Page:
        tab_id = "main"
        url = "https://payments.google.com"

        def run_cdp(self, command: str):
            events.append(command)

    page = _Page()
    manager = browser.BrowserManager()
    manager._instances[19] = SimpleNamespace(
        profile_id=19,
        page=page,
        pid=321,
        state="idle",
        last_active_at=0.0,
    )
    monkeypatch.setattr(manager, "is_running", lambda profile_id: profile_id == 19)
    monkeypatch.setattr(manager, "_instance_pid", lambda instance: 321)
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(manager, "_macos_activate_pid", lambda pid: False)

    assert manager.focus_window(19) is False
    assert events == ["Page.bringToFront"]


def test_macos_focus_skips_reactivation_when_target_is_already_frontmost(monkeypatch):
    events: list[str] = []

    class _Page:
        tab_id = "main"
        url = "https://payments.google.com"

        def run_cdp(self, command: str):
            events.append(command)

    page = _Page()
    manager = browser.BrowserManager()
    manager._instances[20] = SimpleNamespace(
        profile_id=20,
        page=page,
        pid=654,
        state="idle",
        last_active_at=0.0,
    )
    monkeypatch.setattr(manager, "is_running", lambda profile_id: profile_id == 20)
    monkeypatch.setattr(manager, "_instance_pid", lambda instance: 654)
    monkeypatch.setattr(browser.sys, "platform", "darwin")
    monkeypatch.setattr(manager, "_macos_frontmost_pid", lambda: 654)
    monkeypatch.setattr(manager, "_macos_activate_pid", lambda pid: (_ for _ in ()).throw(AssertionError("不应再次激活")))

    assert manager.focus_window(20, only_if_needed=True) is True
    assert events == []


def test_app_version_can_be_injected_by_desktop_host(monkeypatch):
    import app as backend_app

    monkeypatch.setenv("ACCOPS_APP_VERSION", "0.6.0-desktop-test")
    assert backend_app.create_app().version == "0.6.0-desktop-test"
