"""账号删除的关系清理测试。"""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models.orm import Account, Base, BrowserProfile, Group, Tag, account_tags_table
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

    def test_delete_many_removes_selected_accounts_and_reports_missing(self) -> None:
        keep = Account(email="keep@example.com")
        first = Account(email="first@example.com")
        second = Account(email="second@example.com")
        tag = Tag(name="batch-delete")
        first.tags.append(tag)
        self.session.add_all([keep, first, second, tag])
        self.session.commit()
        first_id, second_id, keep_id = first.id, second.id, keep.id

        result = self.service.delete_many([first_id, second_id, second_id, 9999])

        self.assertEqual(result, {"deleted_ids": [first_id, second_id], "missing_ids": [9999]})
        self.assertIsNone(self.session.get(Account, first_id))
        self.assertIsNone(self.session.get(Account, second_id))
        self.assertIsNotNone(self.session.get(Account, keep_id))
        tag_rows = (
            self.session.query(account_tags_table)
            .filter(account_tags_table.c.account_id == first_id)
            .count()
        )
        self.assertEqual(tag_rows, 0)

    def test_delete_many_manager_and_members_in_one_batch(self) -> None:
        manager = Account(email="manager@example.com")
        selected_member = Account(email="selected-member@example.com")
        remaining_member = Account(email="remaining-member@example.com")
        group = Group(name="manager family")
        self.session.add_all([manager, selected_member, remaining_member, group])
        self.session.flush()
        group.main_account_id = manager.id
        manager.family_group_id = group.id
        selected_member.family_group_id = group.id
        remaining_member.family_group_id = group.id
        self.session.commit()
        manager_id, member_id, remaining_id = manager.id, selected_member.id, remaining_member.id

        result = self.service.delete_many([manager_id, member_id])

        self.assertEqual(result["deleted_ids"], [manager_id, member_id])
        self.assertEqual(result["missing_ids"], [])
        self.assertIsNone(self.session.get(Account, manager_id))
        self.assertIsNone(self.session.get(Account, member_id))
        self.assertIsNone(self.session.get(Group, group.id))
        remaining_after = self.session.get(Account, remaining_id)
        self.assertIsNotNone(remaining_after)
        self.assertIsNone(remaining_after.family_group_id)
        self.assertEqual(remaining_after.status, "retired")

    def test_delete_many_empty_list_is_noop(self) -> None:
        self.assertEqual(self.service.delete_many([]), {"deleted_ids": [], "missing_ids": []})

    def test_delete_many_rolls_back_whole_batch_on_failure(self) -> None:
        first = Account(email="rollback-first@example.com")
        second = Account(email="rollback-second@example.com")
        self.session.add_all([first, second])
        self.session.commit()
        first_id, second_id = first.id, second.id

        original_delete = self.session.delete
        account_delete_calls = 0

        def flaky_delete(obj):
            nonlocal account_delete_calls
            if isinstance(obj, Account):
                account_delete_calls += 1
                if account_delete_calls == 2:
                    raise RuntimeError("injected delete failure")
            return original_delete(obj)

        with (
            patch.object(self.session, "delete", side_effect=flaky_delete),
            self.assertRaisesRegex(RuntimeError, "injected delete failure"),
        ):
            self.service.delete_many([first_id, second_id])

        self.session.expire_all()
        self.assertIsNotNone(self.session.get(Account, first_id))
        self.assertIsNotNone(self.session.get(Account, second_id))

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

    def test_delete_account_invalidates_related_batch_results(self) -> None:
        from services.automation.device_signout_batch import device_signout_batch_manager
        from services.automation.password_batch import password_batch_manager

        account = Account(email="batch-cleanup@example.com")
        self.session.add(account)
        self.session.commit()
        account_id = account.id

        with (
            patch.object(password_batch_manager, "discard_deleted_accounts") as clear_change,
            patch.object(device_signout_batch_manager, "discard_deleted_accounts") as clear_signout,
        ):
            self.assertTrue(self.service.delete(account_id))

        clear_change.assert_called_once_with([account_id])
        clear_signout.assert_called_once_with([account_id])


if __name__ == "__main__":
    unittest.main()
