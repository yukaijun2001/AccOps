"""自动存储清理、孤儿目录回收、过期日志清理与后台巡检测试。"""
from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token
from models.database import get_db
from models.orm import Account, Base, BrowserProfile
from routers import browser as browser_router
from routers import settings as settings_router
from services import browser as browser_mod
from services import runtime_config
from services import storage_maintenance as maint_mod


@dataclass
class _FakePage:
    process_id: int
    quit_called: bool = False

    def quit(self) -> None:
        self.quit_called = True


def _make_profile_tree(root: Path, dir_name: str, *, cache_size: int = 1024, cookie_size: int = 256) -> Path:
    pdir = root / dir_name
    (pdir / "Safe Browsing").mkdir(parents=True, exist_ok=True)
    (pdir / "Safe Browsing" / "data.bin").write_bytes(b"c" * cache_size)
    (pdir / "Default" / "Cache").mkdir(parents=True, exist_ok=True)
    (pdir / "Default" / "Cache" / "entry.bin").write_bytes(b"d" * cache_size)
    # 模拟 Chromium 中 Variations 为文件、BudgetDatabase 为目录的跨平台类型差异
    (pdir / "Variations").write_bytes(b"v" * 64)
    (pdir / "Default" / "BudgetDatabase").mkdir(parents=True, exist_ok=True)
    (pdir / "Default" / "BudgetDatabase" / "000001.ldb").write_bytes(b"b" * 128)
    (pdir / "Default" / "Network").mkdir(parents=True, exist_ok=True)
    (pdir / "Default" / "Network" / "Cookies").write_bytes(b"k" * cookie_size)
    (pdir / "Default" / "Preferences").write_text('{"ok": true}')
    return pdir


def _backdate_tree(path: Path, seconds_ago: float) -> None:
    ts = time.time() - seconds_ago
    for entry in sorted(path.rglob("*"), reverse=True):
        os.utime(entry, (ts, ts))
    os.utime(path, (ts, ts))


@pytest.fixture
def storage_env(tmp_path: Path, monkeypatch):
    profiles_dir = tmp_path / "profiles"
    logs_dir = tmp_path / "logs"
    profiles_dir.mkdir()
    logs_dir.mkdir()

    monkeypatch.setattr(browser_mod, "PROFILES_DIR", profiles_dir)
    monkeypatch.setattr(browser_mod, "AUTOMATION_LOGS_DIR", logs_dir)
    monkeypatch.setattr(browser_mod, "POST_STOP_CLEAN_DELAY_SECONDS", 0.01)
    browser_mod.browser_manager._instances.clear()
    maint_mod.storage_maintenance.reset_state()
    runtime_config.invalidate()

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    session_factory = sessionmaker(bind=engine, expire_on_commit=False)

    try:
        yield SimpleNamespace(
            profiles_dir=profiles_dir,
            logs_dir=logs_dir,
            engine=engine,
            session_factory=session_factory,
        )
    finally:
        browser_mod.browser_manager._instances.clear()
        maint_mod.storage_maintenance.reset_state()
        runtime_config.invalidate()
        engine.dispose()


def test_clean_all_caches_cleans_cache_orphans_and_logs_safely(storage_env):
    mgr = browser_mod.BrowserManager()
    active_dir = _make_profile_tree(storage_env.profiles_dir, "active_1111", cache_size=2048)
    running_dir = _make_profile_tree(storage_env.profiles_dir, "running_2222", cache_size=2048)
    old_orphan = _make_profile_tree(storage_env.profiles_dir, "old_orphan_3333", cache_size=1024)
    fresh_orphan = _make_profile_tree(storage_env.profiles_dir, "fresh_orphan_4444", cache_size=1024)
    _backdate_tree(old_orphan, seconds_ago=3600)

    (storage_env.profiles_dir / ".mapping.json").write_text(
        json.dumps(
            {
                "1": active_dir.name,
                "2": running_dir.name,
                "99": old_orphan.name,
                "100": fresh_orphan.name,
            }
        )
    )

    # 模拟 2 号浏览器正在运行
    mgr._instances[2] = browser_mod.BrowserInstance(
        profile_id=2,
        page=_FakePage(process_id=os.getpid()),
        data_dir=str(running_dir),
    )

    # 创建过期日志与近期日志
    old_log_dir = storage_env.logs_dir / "2026-01-01"
    old_log_dir.mkdir()
    old_log = old_log_dir / "trace.log"
    old_log.write_bytes(b"l" * 500)
    _backdate_tree(old_log_dir, seconds_ago=10 * 86400)

    recent_log = storage_env.logs_dir / "recent.log"
    recent_log.write_bytes(b"r" * 300)

    stats = mgr.get_storage_stats(active_profile_ids={1, 2})
    assert stats["profile_count"] == 4
    assert stats["orphan_count"] == 2
    assert stats["orphan_bytes"] > 0
    assert stats["logs_bytes"] == 800
    assert stats["expired_logs_bytes"] == 500

    # 自动清理模式（带 600s 冷静期）：只删 old_orphan，保留 fresh_orphan 与 running_dir
    res = mgr.clean_all_caches(
        active_profile_ids={1, 2},
        clean_orphans=True,
        orphan_grace_seconds=600.0,
        clean_logs=True,
    )
    assert res["cleaned_count"] == 1
    assert res["removed_orphans"] == 1
    assert res["skipped_running"] == 1
    assert res["cleaned_logs"] == 1
    assert res["logs_freed_bytes"] == 500
    assert res["orphan_freed_bytes"] > 0
    assert res["cache_freed_bytes"] == 4096 + 64 + 128
    assert not (active_dir / "Variations").exists()
    assert not (active_dir / "Default" / "BudgetDatabase").exists()

    # 登录态与 Cookies 完整保留
    assert (active_dir / "Default" / "Network" / "Cookies").exists()
    assert (active_dir / "Default" / "Preferences").exists()
    assert not (active_dir / "Default" / "Cache").exists()
    assert not (active_dir / "Safe Browsing").exists()

    # 运行中目录原封不动
    assert (running_dir / "Default" / "Cache").exists()
    # 冷静期外孤儿已删、冷静期内孤儿保留
    assert not old_orphan.exists()
    assert fresh_orphan.exists()
    # 过期日志与空目录已删，近期日志保留
    assert not old_log.exists()
    assert not old_log_dir.exists()
    assert recent_log.exists()

    # mapping 中 99 号孤儿映射已被移除，1/2/100 保留
    mapping_after = json.loads((storage_env.profiles_dir / ".mapping.json").read_text())
    assert "99" not in mapping_after
    assert "1" in mapping_after and "2" in mapping_after and "100" in mapping_after

    # active_profile_ids=None 时保守不删除任何孤儿
    res_conservative = mgr.clean_all_caches(
        active_profile_ids=None,
        clean_orphans=True,
        orphan_grace_seconds=0.0,
    )
    assert res_conservative["removed_orphans"] == 0
    assert fresh_orphan.exists()

    # 手动立即清理（grace=0）立即回收 fresh_orphan
    res_manual = mgr.clean_all_caches(
        active_profile_ids={1, 2},
        clean_orphans=True,
        orphan_grace_seconds=0.0,
    )
    assert res_manual["removed_orphans"] == 1
    assert not fresh_orphan.exists()


def test_stop_browser_triggers_post_stop_cache_cleanup(storage_env, monkeypatch):
    pdir = _make_profile_tree(storage_env.profiles_dir, "poststop_5555", cache_size=1024)
    mgr = browser_mod.BrowserManager()
    recorded: list[tuple[dict, str]] = []

    monkeypatch.setattr(browser_mod.BrowserManager, "_is_auto_clean_enabled", staticmethod(lambda: True))
    monkeypatch.setattr(
        maint_mod.storage_maintenance,
        "record_cleanup",
        lambda result, *, trigger, persist=True: recorded.append((result, trigger)) or result,
    )

    async def _run():
        page = _FakePage(process_id=os.getpid())
        mgr._instances[5] = browser_mod.BrowserInstance(
            profile_id=5,
            page=page,
            data_dir=str(pdir),
        )
        await mgr.stop(5)
        await asyncio.sleep(0.1)
        assert page.quit_called is True

    asyncio.run(_run())

    assert not (pdir / "Default" / "Cache").exists()
    assert (pdir / "Default" / "Network" / "Cookies").exists()
    assert len(recorded) == 1
    assert recorded[0][1] == "browser_stop"
    assert recorded[0][0]["freed_bytes"] == 2048 + 64 + 128


def test_stop_browser_skips_cleanup_when_disabled(storage_env, monkeypatch):
    pdir = _make_profile_tree(storage_env.profiles_dir, "disabled_6666", cache_size=1024)
    mgr = browser_mod.BrowserManager()
    monkeypatch.setattr(browser_mod.BrowserManager, "_is_auto_clean_enabled", staticmethod(lambda: False))

    async def _run():
        mgr._instances[6] = browser_mod.BrowserInstance(
            profile_id=6,
            page=_FakePage(process_id=os.getpid()),
            data_dir=str(pdir),
        )
        await mgr.stop(6)
        await asyncio.sleep(0.05)

    asyncio.run(_run())
    assert (pdir / "Default" / "Cache").exists()


def test_maintenance_run_tick_respects_toggle_interval_and_threshold(storage_env, monkeypatch):
    orphan = _make_profile_tree(storage_env.profiles_dir, "orphan_7777", cache_size=1024)
    _backdate_tree(orphan, seconds_ago=3600)

    # 塞入一个僵尸实例
    browser_mod.browser_manager._instances[88] = browser_mod.BrowserInstance(
        profile_id=88,
        page=_FakePage(process_id=999_999_999),
        data_dir="",
    )

    persisted: list[dict] = []
    monkeypatch.setattr(maint_mod, "_load_active_profile_ids", lambda: set())
    monkeypatch.setattr(maint_mod, "_read_persisted_record", lambda: persisted[-1] if persisted else None)
    monkeypatch.setattr(maint_mod, "_write_persisted_record", lambda rec: persisted.append(rec))

    # 1. 自动清理关闭：仍然剔除僵尸，但不删孤儿目录
    monkeypatch.setattr(runtime_config, "get_bool", lambda k: False)
    res_off = asyncio.run(maint_mod.storage_maintenance.run_tick(is_startup=True))
    assert res_off is None
    assert 88 not in browser_mod.browser_manager._instances
    assert orphan.exists()

    # 2. 开启自动清理：首次巡检清理孤儿并持久化记录
    monkeypatch.setattr(runtime_config, "get_bool", lambda k: True)
    base_ts = 1_800_000_000.0
    res_startup = asyncio.run(
        maint_mod.storage_maintenance.run_tick(is_startup=True, now_ts=base_ts)
    )
    assert res_startup is not None
    assert res_startup["trigger"] == "startup"
    assert res_startup["removed_orphans"] == 1
    assert not orphan.exists()
    assert len(persisted) == 1

    # 3. 1 小时后（未满 24h 且低于阈值）：跳过
    small_orphan = _make_profile_tree(storage_env.profiles_dir, "small_8888", cache_size=512)
    _backdate_tree(small_orphan, seconds_ago=3600)
    res_skip = asyncio.run(
        maint_mod.storage_maintenance.run_tick(is_startup=False, now_ts=base_ts + 3600)
    )
    assert res_skip is None
    assert small_orphan.exists()

    # 4. 调低阈值测试超阈值提前触发
    monkeypatch.setattr(maint_mod, "AUTO_CLEAN_THRESHOLD_BYTES", 100)
    res_threshold = asyncio.run(
        maint_mod.storage_maintenance.run_tick(is_startup=False, now_ts=base_ts + 7200)
    )
    assert res_threshold is not None
    assert res_threshold["trigger"] == "threshold"
    assert res_threshold["removed_orphans"] == 1
    assert not small_orphan.exists()

    # 5. 满 24h 后触发 scheduled
    monkeypatch.setattr(maint_mod, "AUTO_CLEAN_THRESHOLD_BYTES", 500 * 1024 * 1024)
    res_scheduled = asyncio.run(
        maint_mod.storage_maintenance.run_tick(
            is_startup=False,
            now_ts=base_ts + 7200 + maint_mod.AUTO_CLEAN_INTERVAL_SECONDS + 10,
        )
    )
    assert res_scheduled is not None
    assert res_scheduled["trigger"] == "scheduled"


def test_storage_and_settings_endpoints(storage_env, monkeypatch):
    with storage_env.session_factory() as session:
        acct = Account(email="live@example.com")
        session.add(acct)
        session.flush()
        profile = BrowserProfile(name="Live", account_id=acct.id)
        session.add(profile)
        session.commit()
        live_pid = profile.id

    live_dir = _make_profile_tree(storage_env.profiles_dir, "live_1111", cache_size=1024)
    orphan_dir = _make_profile_tree(storage_env.profiles_dir, "orphan_2222", cache_size=1024)
    (storage_env.profiles_dir / ".mapping.json").write_text(
        json.dumps({str(live_pid): live_dir.name, "999": orphan_dir.name})
    )

    # 让 runtime_config 和 storage_maintenance 共享同一套测试 DB
    from contextlib import contextmanager

    @contextmanager
    def _override_ctx():
        with storage_env.session_factory() as sess:
            yield sess
            sess.commit()

    import models.database as db_mod

    monkeypatch.setattr(db_mod, "get_db_session", _override_ctx)

    app = FastAPI()
    app.include_router(browser_router.router, prefix="/api/v1")
    app.include_router(settings_router.router, prefix="/api/v1")

    def override_db():
        with storage_env.session_factory() as sess:
            yield sess

    app.dependency_overrides[get_db] = override_db
    token = create_access_token({"sub": "tester"})

    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        # 默认 auto_clean_storage=True
        s1 = client.get("/api/v1/settings")
        assert s1.status_code == 200
        assert s1.json()["auto_clean_storage"] is True

        # 更新开关
        s2 = client.put("/api/v1/settings", json={"auto_clean_storage": False})
        assert s2.status_code == 200
        assert s2.json()["auto_clean_storage"] is False

        # 存储统计包含孤儿信息与自动清理开关状态
        st = client.get("/api/v1/browser-profiles/storage/stats")
        assert st.status_code == 200
        st_data = st.json()
        assert st_data["profile_count"] == 2
        assert st_data["orphan_count"] == 1
        assert st_data["orphan_bytes"] > 0
        assert st_data["auto_clean_enabled"] is False
        assert st_data["last_auto_clean"] is None

        # 手动清理一次清理缓存 + 孤儿（无冷静期等待）并记录 last_auto_clean
        cl = client.post("/api/v1/browser-profiles/storage/clean")
        assert cl.status_code == 200
        cl_data = cl.json()
        assert cl_data["cleaned_count"] == 1
        assert cl_data["removed_orphans"] == 1
        assert not orphan_dir.exists()
        assert (live_dir / "Default" / "Network" / "Cookies").exists()

        st2 = client.get("/api/v1/browser-profiles/storage/stats")
        assert st2.status_code == 200
        st2_data = st2.json()
        assert st2_data["orphan_count"] == 0
        assert st2_data["last_auto_clean"] is not None
        assert st2_data["last_auto_clean"]["trigger"] == "manual"
