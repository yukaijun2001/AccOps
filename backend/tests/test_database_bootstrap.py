"""使用隔离的内存连接跑实际 Alembic 环境，不访问配置中的数据库。"""
from pathlib import Path
from unittest.mock import Mock

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import sessionmaker

from models import database
from models.orm import Base

URL = "postgresql://localhost/example?application_name=AccOps%20setup"


@pytest.fixture
def candidate(monkeypatch):
    engine = create_engine("sqlite://")

    def build(url, **kwargs):
        assert url == URL
        return engine

    monkeypatch.setattr(database, "create_engine", build)
    monkeypatch.setattr("logging.config.fileConfig", Mock(side_effect=AssertionError("不应覆盖应用日志")))
    yield engine
    engine.dispose()


def test_empty_database_is_stamped_and_second_start_preserves_data(candidate):
    previous = database.engine
    database.run_migrations(URL)
    assert set(inspect(candidate).get_table_names()) == set(Base.metadata.tables) | {"alembic_version"}
    cfg = Config(str(Path(database.__file__).resolve().parents[1] / "alembic.ini"))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    with candidate.begin() as conn:
        assert conn.scalar(text("SELECT version_num FROM alembic_version")) == head
        conn.execute(text("INSERT INTO config (key, value) VALUES ('keep', 'yes')"))
    database.run_migrations(URL)
    with candidate.connect() as conn:
        assert conn.scalar(text("SELECT value FROM config WHERE key = 'keep'")) == "yes"
    assert database.engine is previous


def test_partial_database_fails_upgrade_without_fallback(candidate):
    with candidate.begin() as conn:
        conn.execute(text("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT)"))
    with pytest.raises(OperationalError, match="invite_results"):
        database.run_migrations(URL)
    assert not inspect(candidate).has_table("accounts")


def test_existing_head_missing_tables_is_not_silently_repaired(candidate):
    database.run_migrations(URL)
    with candidate.begin() as conn:
        conn.execute(text("DROP TABLE config"))
    with pytest.raises(RuntimeError, match="缺少必要"):
        database.run_migrations(URL)
    assert not inspect(candidate).has_table("config")


def test_configure_rebinds_original_factory_only_when_requested(candidate, monkeypatch):
    previous = Mock()
    factory = sessionmaker()
    monkeypatch.setattr(database, "engine", previous)
    monkeypatch.setattr(database, "SessionLocal", factory)
    database.run_migrations(URL)
    previous.dispose.assert_not_called()
    database.configure_database(URL)
    previous.dispose.assert_called_once_with()
    with factory() as session:
        assert session.get_bind() is candidate
