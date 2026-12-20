"""账号删除的关系清理测试。"""

import unittest

from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

from models.orm import Account, Base, Group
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


if __name__ == "__main__":
    unittest.main()
