"""使用隔离文件和替换的数据库边界检查启动/恢复及配置 API。"""

from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import config
from app import create_app
from deps import create_access_token
from models import database
from routers import environment

URL = "postgresql://localhost/db?sslmode=prefer&application_name=AccOps%20test"
STATUS = "/api/v1/environment/status"
SETUP = "/api/v1/environment/setup"
SETTINGS = "/api/v1/settings/environment"


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    defaults = config.Environment()
    monkeypatch.setattr(config, "DOCKER", False)
    monkeypatch.setattr(config, "DESKTOP", False)
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    monkeypatch.setattr(config, "ACTIVE", defaults)
    monkeypatch.setattr(config, "PORT", defaults.port)
    monkeypatch.setattr(config, "FRONTEND_PORT", defaults.frontend_port)
    monkeypatch.setattr(config, "PROXY_HOST", defaults.host)
    monkeypatch.setattr(config, "DATABASE_URL", defaults.database_url)
    monkeypatch.setattr(config, "SECRET_KEY", defaults.secret_key)
    monkeypatch.setattr(config, "ACCESS_TOKEN_EXPIRE_MINUTES", defaults.token_expire_minutes)
    monkeypatch.setattr(database, "run_migrations", Mock())
    monkeypatch.setattr(database, "configure_database", Mock())
    monkeypatch.setattr(environment, "_test_connection", Mock())
    monkeypatch.setattr(environment, "_check_bind", Mock())


def local_client():
    return TestClient(
        create_app(),
        base_url="http://127.0.0.1:17893",
        client=("127.0.0.1", 32119),
        headers={"Origin": "http://localhost:17894"},
    )


@pytest.fixture
def client():
    with local_client() as c:
        yield c


def login(client):
    client.headers.update({"Authorization": "Bearer " + create_access_token({"sub": "user"})})


def test_fresh_start_blocks_business_until_one_time_setup(client, tmp_path):
    initial = client.get(STATUS)
    assert initial.status_code == 200 and initial.json()["ready"] is False and not initial.json()["configured"]
    assert initial.headers["cache-control"] == "no-store"
    assert client.get("/api/v1/auth/check-setup").status_code == 503
    with pytest.raises(WebSocketDisconnect) as disconnect, client.websocket_connect("/api/v1/ws/automation"):
        pytest.fail("数据库就绪之前不允许 WebSocket 连接")
    assert disconnect.value.code == 1013
    database.run_migrations.assert_not_called()
    database.run_migrations.side_effect = RuntimeError(URL)
    result = client.post(SETUP, json={"database_url": URL})
    assert result.status_code == 400 and URL not in result.text and not (tmp_path / "environment.json").exists()
    database.run_migrations.side_effect = None
    setup = client.post(SETUP, json={"database_url": URL})
    assert setup.json() == {
        "configured": True,
        "ready": True,
        "message": "",
        "docker": False,
        "desktop": False,
    }
    database.configure_database.assert_called_once_with(URL)
    assert config.DATABASE_URL == URL
    assert config.load_environment(tmp_path, tmp_path / ".env", {}) == config.ACTIVE
    assert client.post(SETUP, json={"database_url": URL}).status_code == 409
    assert client.get(SETTINGS).status_code == client.put(SETTINGS, json={}).status_code == 401
    assert (
        client.post("/api/v1/auth/setup", json={}, headers={"Origin": "https://elsewhere.invalid"}).status_code == 403
    )


def test_local_setup_validates_origin_host_and_body(client):
    for headers in ({"Origin": "http://elsewhere.invalid"}, {"Host": "elsewhere.invalid"}):
        assert client.post(SETUP, json={"database_url": URL}, headers=headers).status_code == 403
    for value in (URL + "&service=mydb", "sqlite:///local", "postgresql:///db", [URL]):
        error = client.post(SETUP, json={"database_url": value})
        assert error.status_code == 422 and URL not in error.text
    database.run_migrations.assert_not_called()


def test_failed_start_requires_one_time_local_recovery(tmp_path):
    config.ACTIVE = config.Environment(database_url=URL)
    database.run_migrations.side_effect = RuntimeError(URL)
    with local_client() as client:
        code_file = tmp_path / "recovery-code"
        code = code_file.read_text()
        assert code_file.stat().st_mode & 0o777 == 0o600
        status = client.get(STATUS)
        assert status.json()["configured"] and not status.json()["ready"]
        assert code not in status.text and URL not in status.text
        assert client.post(SETUP, json={"recovery_code": "bad"}).status_code == 403
        database.run_migrations.side_effect = None
        assert client.post(SETUP, json={"recovery_code": code}).json()["ready"]
        database.configure_database.assert_called_once_with(URL)
        assert not code_file.exists()


def test_delta_validation_secrets_and_restart(client, tmp_path):
    assert client.post(SETUP, json={"database_url": URL}).status_code == 200
    login(client)
    key = config.SECRET_KEY
    file = tmp_path / "environment.json"
    before = file.read_bytes()
    for changes in (
        {"unknown": URL},
        {"port": 17894},
        {"frontend_port": 0},
        {"token_expire_minutes": -1},
        {"secret_key": "short"},
        {"cors_origins": ["https://example.org/path"]},
        {"host": "elsewhere.invalid"},
    ):
        res = client.put(SETTINGS, json=changes)
        assert res.status_code == 422 and URL not in res.text and file.read_bytes() == before
    response = client.put(SETTINGS, json={"token_expire_minutes": 45})
    assert not response.json()["restart_required"] and config.ACCESS_TOKEN_EXPIRE_MINUTES == 45
    changed = client.put(SETTINGS, json={"frontend_port": 19993, "oauth_client_secret": "dont-return-me"})
    assert changed.json()["restart_required"] and changed.json()["oauth_client_secret_configured"]
    assert changed.json()["cors_origins"] == config.default_origins(19993)
    assert all(s not in changed.text for s in (URL, key, "dont-return-me"))
    assert client.get(SETTINGS).json() == changed.json()
    assert config.ACTIVE.frontend_port == 17894 and not config.ACTIVE.oauth_client_secret
    assert config.load_environment(tmp_path, tmp_path / ".env", {}).oauth_client_secret == "dont-return-me"
    cleared = client.put(SETTINGS, json={"oauth_client_secret": "", "frontend_port": 17894})
    assert not cleared.json()["restart_required"] and not cleared.json()["oauth_client_secret_configured"]


def test_changing_db_probes_without_rebinding_or_reusing_key(client, tmp_path):
    client.post(SETUP, json={"database_url": URL})
    login(client)
    old_key = config.SECRET_KEY
    target = "postgresql+psycopg2://localhost/other"
    changed = client.put(SETTINGS, json={"database_url": target})
    assert changed.status_code == 200 and changed.json()["restart_required"]
    environment._test_connection.assert_called_once_with(target)
    database.run_migrations.assert_called_once_with(URL)
    database.configure_database.assert_called_once_with(URL)
    assert config.DATABASE_URL == URL and old_key == config.SECRET_KEY
    saved = config.load_environment(tmp_path, tmp_path / ".env", {})
    assert saved.database_url == target and saved.secret_key != old_key


def test_write_failure_preserves_active_and_saved_settings(client, tmp_path, monkeypatch):
    client.post(SETUP, json={"database_url": URL})
    login(client)
    file = tmp_path / "environment.json"
    before = file.read_bytes()
    active = config.ACTIVE
    monkeypatch.setattr(config.os, "replace", Mock(side_effect=OSError("disk full")))
    result = client.put(SETTINGS, json={"token_expire_minutes": 45, "oauth_client_id": "changed"})
    assert result.status_code == 500
    assert file.read_bytes() == before and list(tmp_path.iterdir()) == [file]
    assert active == config.ACTIVE and active.token_expire_minutes == config.ACCESS_TOKEN_EXPIRE_MINUTES
    assert not client.get(SETTINGS).json()["restart_required"]


def test_preflight_skips_current_ports_and_checks_changed_addresses(client):
    client.post(SETUP, json={"database_url": URL})
    login(client)
    swapped = {"port": config.FRONTEND_PORT, "frontend_port": config.PORT}
    assert client.put(SETTINGS, json=swapped).status_code == 200
    environment._check_bind.assert_not_called()
    assert client.put(SETTINGS, json={"host": "0.0.0.0"}).status_code == 200
    environment._check_bind.assert_called_once_with("0.0.0.0", 0)
    assert client.put(SETTINGS, json={"frontend_port": 19001}).status_code == 200
    environment._check_bind.assert_called_with("127.0.0.1", 19001)


def test_compose_owns_database_and_internal_addresses(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOCKER", True)
    config.ACTIVE = config.Environment(host="0.0.0.0", database_url=URL)
    with local_client() as c:
        database.configure_database.assert_called_once_with(URL)
        assert c.get(STATUS).json()["ready"]
        login(c)
        for field in ("host", "port", "database_url"):
            assert c.put(SETTINGS, json={field: "invalid"}).status_code == 422
        result = c.put(SETTINGS, json={"frontend_port": 18234})
        assert result.json()["docker"] and result.json()["restart_required"]
        assert URL not in (tmp_path / "environment.json").read_text()
        environment._check_bind.assert_not_called()
        environment._test_connection.assert_not_called()


def test_desktop_settings_report_mode_lock_runtime_and_allow_user_preferences(
    client,
    tmp_path,
    monkeypatch,
):
    client.post(SETUP, json={"database_url": URL})
    login(client)
    monkeypatch.setattr(config, "DESKTOP", True)

    current = client.get(SETTINGS)
    assert current.status_code == 200
    assert current.json()["desktop"] is True
    headless = client.put("/api/v1/settings", json={"headless_mode": True})
    assert headless.status_code == 409
    assert "有头 Chrome" in headless.json()["detail"]

    file = tmp_path / "environment.json"
    before = file.read_bytes()
    locked_values = {
        "host": "0.0.0.0",
        "port": 19001,
        "frontend_port": 19002,
        "cors_origins": ["http://elsewhere.invalid"],
        "database_url": "postgresql+psycopg2://localhost/other",
        "secret_key": "z" * 48,
    }
    for field, value in locked_values.items():
        response = client.put(SETTINGS, json={field: value})
        assert response.status_code == 409
        assert "桌面客户端" in response.json()["detail"]
        assert field in response.json()["detail"]
        assert URL not in response.text
        assert file.read_bytes() == before

    allowed = client.put(
        SETTINGS,
        json={
            "token_expire_minutes": 45,
            "oauth_client_id": "desktop-client",
            "oauth_client_secret": "desktop-secret",
        },
    )
    assert allowed.status_code == 200
    assert allowed.json()["desktop"] is True
    assert allowed.json()["oauth_client_id"] == "desktop-client"
    assert allowed.json()["oauth_client_secret_configured"] is True
    assert config.ACCESS_TOKEN_EXPIRE_MINUTES == 45
    assert "desktop-secret" not in allowed.text
    assert URL not in allowed.text


def test_compose_bootstrap_only_through_frontend(monkeypatch):
    monkeypatch.setattr(config, "DOCKER", True)
    config.ACTIVE = config.Environment(host="0.0.0.0", database_url=URL)
    proxy = "172.25.0.8"
    monkeypatch.setattr(environment.socket, "gethostbyname_ex", lambda name: (name, [], [proxy]))
    base = "http://127.0.0.1:17894"
    for peer, origin, expected in [
        (proxy, base, 409),
        (proxy, "https://elsewhere.invalid", 403),
        ("172.25.0.10", base, 403),
    ]:
        with TestClient(create_app(), base_url=base, client=(peer, 12345)) as c:
            res = c.post(SETUP, json={}, headers={"Origin": origin, "X-Forwarded-For": proxy})
            assert res.status_code == expected
