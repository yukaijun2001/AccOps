"""数据库引擎与会话管理"""
import logging
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, inspect, pool
from sqlalchemy.orm import Session, sessionmaker

logger = logging.getLogger(__name__)

engine: Engine | None = None
SessionLocal = sessionmaker(autoflush=False)


def configure_database(database_url: str) -> None:
    """仅在迁移成功后绑定，保留其他模块已引用的同一个 sessionmaker。"""
    global engine
    new_engine = create_engine(
        database_url,
        pool_pre_ping=True,
        pool_size=10,
        max_overflow=10,
        pool_timeout=30,
        connect_args={"connect_timeout": 5},  # 仅限制建连，不影响长查询
    )
    SessionLocal.configure(bind=new_engine)
    previous, engine = engine, new_engine
    if previous is not None:
        previous.dispose()


def run_migrations(database_url: str | None = None) -> None:
    """独立事务初始化空库或升级旧库；失败直接回滚，不切换当前连接池。"""
    from alembic.config import Config

    from alembic import command
    from models.orm import Base

    if database_url is None:
        from config import DATABASE_URL

        database_url = DATABASE_URL

    alembic_cfg = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    candidate = create_engine(database_url, poolclass=pool.NullPool, connect_args={"connect_timeout": 5})
    with candidate.begin() as connection:
        alembic_cfg.attributes["connection"] = connection
        inspector = inspect(connection)
        # 首个历史 revision 从删除旧表开始，不能用于新库。绝不在升级失败后补建表。
        if not inspector.get_table_names() and not inspector.get_view_names():
            Base.metadata.create_all(connection, checkfirst=False)
            command.stamp(alembic_cfg, "head")
        else:
            command.upgrade(alembic_cfg, "head")
            if set(Base.metadata.tables) - set(inspect(connection).get_table_names()):
                raise RuntimeError("已有数据库缺少必要的应用表，请检查迁移记录")
    logger.info("[schema] Alembic migrations applied successfully")


def get_db() -> Generator[Session, None, None]:
    """FastAPI 依赖项：获取数据库会话"""
    db = SessionLocal()
    try:
        yield db
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


@contextmanager
def get_db_session() -> Generator[Session, None, None]:
    """Context manager for database sessions outside of request context (background tasks).

    Automatically commits on success, rolls back on exception, and always closes.
    """
    db = SessionLocal()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
