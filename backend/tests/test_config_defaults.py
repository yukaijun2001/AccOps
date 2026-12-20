"""启动配置仅在隔离目录内加载和持久化。"""

import config


def test_defaults_are_local_and_no_database_or_shared_secret_is_assumed(tmp_path):
    initial = config.load_environment(tmp_path, tmp_path / ".env", {})
    assert (initial.host, initial.port, initial.frontend_port) == ("127.0.0.1", 17893, 17894)
    assert initial.origins == ["http://localhost:17894", "http://127.0.0.1:17894"]
    assert not initial.database_url
    assert len(initial.secret_key) >= 32
    assert initial.secret_key != config.Environment().secret_key
    assert not (tmp_path / "environment.json").exists()


def test_legacy_env_is_imported_once_and_secret_is_stable_after_save(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOCKER", False)
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    dotenv = tmp_path / ".env"
    dotenv.write_text("GAM_DATABASE_URL=postgresql://localhost/demo\nGAM_PORT=19991\nGAM_SECRET_KEY=short\n")
    initial = config.load_environment(tmp_path, dotenv, {"GAM_PORT": "19992"})
    assert initial.port == 19992
    assert initial.database_url == "postgresql://localhost/demo"
    assert len(initial.secret_key) >= 32
    config.save_environment(initial)
    assert (tmp_path / "environment.json").stat().st_mode & 0o777 == 0o600
    restored = config.load_environment(tmp_path, dotenv, {"GAM_PORT": "19993"})
    assert restored == initial


def test_docker_volume_preserves_settings_but_not_postgres_credentials(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DOCKER", True)
    monkeypatch.setattr(config, "RUNTIME_DIR", tmp_path)
    dotenv = tmp_path / ".env"
    dotenv.write_text("GAM_DATABASE_URL=postgresql://localhost/ignored")
    env = {"ACCOPS_DOCKER": "1", "GAM_DATABASE_URL": "postgresql://postgres:5432/accops"}
    initial = config.load_environment(tmp_path, dotenv, env)
    assert initial.host == "0.0.0.0" and initial.database_url == env["GAM_DATABASE_URL"]
    initial.frontend_port = 19012
    config.save_environment(initial)
    assert "database_url" not in (tmp_path / "environment.json").read_text()
    preview = config.load_environment(tmp_path, dotenv, {"ACCOPS_DOCKER": "1"})
    assert preview.frontend_port == 19012 and not preview.database_url
    assert config.load_environment(tmp_path, dotenv, env) == initial
