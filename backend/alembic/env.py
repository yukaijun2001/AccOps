"""Alembic environment configuration.

Reads DATABASE_URL from the project config module and uses
the ORM Base.metadata for autogenerate support.
"""
import sys
from logging.config import fileConfig
from pathlib import Path

from sqlalchemy import Connection, create_engine, pool

from alembic import context

# Ensure the backend directory is on sys.path so that
# `config` and `models` can be imported when running
# alembic from any working directory.
_backend_dir = str(Path(__file__).resolve().parents[1])
if _backend_dir not in sys.path:
    sys.path.insert(0, _backend_dir)

from models.orm import Base  # noqa: E402

# Alembic Config object — gives access to alembic.ini values.
alembic_cfg = context.config

# 由应用调用时复用调用者的事务及日志，不从配置重新连接另一个库。
connection = alembic_cfg.attributes.get("connection")
if connection is None and alembic_cfg.config_file_name is not None:
    fileConfig(alembic_cfg.config_file_name, disable_existing_loggers=False)

# MetaData for autogenerate support.
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode.

    Configures the context with just a URL (no Engine needed).
    Calls to context.execute() emit SQL to the script output.
    """
    from config import DATABASE_URL

    context.configure(
        url=DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online(conn: Connection) -> None:
    context.configure(connection=conn, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
elif connection is not None:
    run_migrations_online(connection)
else:
    # CLI 直接传入 URL，避免 ConfigParser 对密码中的 % 编码做插值。
    from config import DATABASE_URL

    with create_engine(DATABASE_URL, poolclass=pool.NullPool).connect() as conn:
        run_migrations_online(conn)
