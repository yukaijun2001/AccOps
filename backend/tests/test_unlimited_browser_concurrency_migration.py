from pathlib import Path
from unittest.mock import Mock

from alembic.config import Config
from sqlalchemy import create_engine, text

from alembic import command
from models import database

DATABASE_URL = "postgresql://localhost/example?application_name=AccOps%20test"


def test_migration_resets_saved_browser_concurrency_to_unlimited(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "create_engine", lambda *_args, **_kwargs: engine)
    monkeypatch.setattr(
        "logging.config.fileConfig",
        Mock(side_effect=AssertionError("测试不应覆盖应用日志")),
    )

    database.run_migrations(DATABASE_URL)
    cfg = Config(
        str(Path(database.__file__).resolve().parents[1] / "alembic.ini")
    )
    with engine.begin() as conn:
        cfg.attributes["connection"] = conn
        command.downgrade(cfg, "e2c4a7b91d30")
        conn.execute(
            text(
                "INSERT INTO config (key, value) "
                "VALUES ('max_concurrent_browsers', '10'), "
                "('browser_idle_timeout_minutes', '20')"
            )
        )

    database.run_migrations(DATABASE_URL)

    with engine.connect() as conn:
        concurrency = conn.scalar(
            text(
                "SELECT value FROM config "
                "WHERE key = 'max_concurrent_browsers'"
            )
        )
        idle_timeout = conn.scalar(
            text(
                "SELECT value FROM config "
                "WHERE key = 'browser_idle_timeout_minutes'"
            )
        )
        assert concurrency == "0"
        assert idle_timeout == "20"

    engine.dispose()
