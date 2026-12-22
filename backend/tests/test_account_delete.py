"""账号删除的关系清理测试。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models.orm import Account, Base, BrowserProfile, Group
from services import browser as browser_mod
from services.account import AccountService


class AccountDeleteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.engine = create_engine("sqlite:///:memory:")

        # SQLite 默认不检查外键；打开后才能覆盖生产 PostgreSQL 的约束行为。
        @event.listens_for(self.engine, "connect")
        def _enable_foreign_keys(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        Base.metadata.create_all(self.engine)
        self.session = sessionmaker(bind=self.engine, expire_on_commit=False)()
        self.service = AccountService(self.session)

    def tearDown(self) -> None:
        self.session.close()
        self.engine.dispose()

    def test_delete_family_manager_removes_local_group_and_membership(self) -> None:
        manager = Account(email="manager@example.com", family_group_id=None)
        member = Account(email="member@example.com")
        group = Group(name="manager family")
        self.session.add_all([manager, member, group])
        self.session.flush()
        group.main_account_id = manager.id
        manager.family_group_id = group.id
        member.family_group_id = group.id
        self.session.commit()

        self.assertTrue(self.service.delete(manager.id))
        self.assertIsNone(self.session.get(Account, manager.id))
        self.assertIsNone(self.session.get(Group, group.id))
        member_after = self.session.get(Account, member.id)
        self.assertIsNotNone(member_after)
        self.assertIsNone(member_after.family_group_id)
        self.assertEqual(member_after.status, "retired")

    def test_delete_regular_member_keeps_group_and_manager(self) -> None:
        manager = Account(email="manager@example.com")
        member = Account(email="member@example.com")
        group = Group(name="manager family")
        self.session.add_all([manager, member, group])
        self.session.flush()
        group.main_account_id = manager.id
        manager.family_group_id = group.id
        member.family_group_id = group.id
        self.session.commit()

        self.assertTrue(self.service.delete(member.id))
        self.assertIsNone(self.session.get(Account, member.id))
        self.assertIsNotNone(self.session.get(Account, manager.id))
        self.assertIsNotNone(self.session.get(Group, group.id))
        self.assertEqual(self.session.get(Group, group.id).main_account_id, manager.id)

    def test_delete_missing_account_returns_false(self) -> None:
        self.assertFalse(self.service.delete(9999))

    def test_delete_account_cleans_stopped_profile_disk_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            profiles_root = Path(tmpdir)
            account = Account(email="diskclean@example.com")
            self.session.add(account)
            self.session.flush()
            profile = BrowserProfile(name="P1", account_id=account.id)
            self.session.add(profile)
            self.session.commit()

            pdir = profiles_root / "diskclean_abcd1234"
            pdir.mkdir(parents=True)
            (pdir / "dummy.bin").write_bytes(b"x" * 128)
            (profiles_root / ".mapping.json").write_text(
                json.dumps({str(profile.id): pdir.name})
            )

            with patch.object(browser_mod, "PROFILES_DIR", profiles_root):
                self.assertTrue(self.service.delete(account.id))

            self.assertFalse(pdir.exists())
            mapping = json.loads((profiles_root / ".mapping.json").read_text())
            self.assertNotIn(str(profile.id), mapping)

    def test_delete_account_skips_running_profile_dir_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            profiles_root = Path(tmpdir)
            account = Account(email="running@example.com")
            self.session.add(account)
            self.session.flush()
            profile = BrowserProfile(name="P2", account_id=account.id)
            self.session.add(profile)
            self.session.commit()

            pdir = profiles_root / "running_12345678"
            pdir.mkdir(parents=True)
            (profiles_root / ".mapping.json").write_text(
                json.dumps({str(profile.id): pdir.name})
            )

            with (
                patch.object(browser_mod, "PROFILES_DIR", profiles_root),
                patch.object(browser_mod.browser_manager, "is_running", return_value=True),
            ):
                self.assertTrue(self.service.delete(account.id))

            # 运行中不强删磁盘目录，交由后台孤儿巡检在停止后回收
            self.assertTrue(pdir.exists())


if __name__ == "__main__":
    unittest.main()
