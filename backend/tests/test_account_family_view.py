"""账号列表家庭组归属、筛选与按组聚拢视图测试"""
import unittest
from datetime import UTC, datetime, timedelta

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from models.orm import Account, Base, Group
from routers.accounts import list_accounts
from services.account import AccountService


class AccountFamilyViewTests(unittest.TestCase):
    def setUp(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        Base.metadata.create_all(engine)
        session_factory = sessionmaker(bind=engine, expire_on_commit=False)
        self.db = session_factory()
        self.svc = AccountService(self.db)

        base_time = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)

        # 家庭组 A：1 管理 + 1 成员 + 1 待接受
        self.group_a = Group(name="美区A组", member_count=3)
        self.group_b = Group(name="美区B组", member_count=2)
        self.db.add_all([self.group_a, self.group_b])
        self.db.flush()

        self.owner_a = Account(
            email="owner_a@gmail.com",
            family_group_id=self.group_a.id,
            region_code="US",
            region_source="verified",
            created_at=base_time + timedelta(minutes=1),
        )
        self.member_a = Account(
            email="member_a@gmail.com",
            family_group_id=self.group_a.id,
            region_code="US",
            region_source="verified",
            created_at=base_time + timedelta(minutes=5),
        )
        self.pending_a = Account(
            email="pending_a@gmail.com",
            family_group_id=self.group_a.id,
            is_family_pending=True,
            region_code="VN",
            region_source="verified",
            created_at=base_time + timedelta(minutes=3),
        )
        self.owner_b = Account(
            email="owner_b@gmail.com",
            family_group_id=self.group_b.id,
            region_code="US",
            region_source="manual",
            created_at=base_time + timedelta(minutes=2),
        )
        self.member_b = Account(
            email="member_b@gmail.com",
            family_group_id=self.group_b.id,
            region_code="US",
            region_source="verified",
            created_at=base_time + timedelta(minutes=4),
        )
        self.solo = Account(
            email="solo@gmail.com",
            family_group_id=None,
            region_code="",
            created_at=base_time + timedelta(minutes=6),
        )
        self.db.add_all([
            self.owner_a,
            self.member_a,
            self.pending_a,
            self.owner_b,
            self.member_b,
            self.solo,
        ])
        self.db.flush()

        self.group_a.main_account_id = self.owner_a.id
        self.group_b.main_account_id = self.owner_b.id
        self.db.commit()

    def tearDown(self) -> None:
        self.db.close()

    def test_account_dict_includes_family_owner_and_members(self) -> None:
        items, total = self.svc.get_all(page=1, page_size=20)
        self.assertEqual(total, 6)
        by_email = {item["email"]: item for item in items}

        member_a = by_email["member_a@gmail.com"]
        self.assertEqual(member_a["family_group_name"], "美区A组")
        self.assertEqual(member_a["family_owner_id"], self.owner_a.id)
        self.assertEqual(member_a["family_owner_email"], "owner_a@gmail.com")
        self.assertEqual(
            [m["email"] for m in member_a["family_members"]],
            ["owner_a@gmail.com", "member_a@gmail.com", "pending_a@gmail.com"],
        )
        self.assertTrue(member_a["family_members"][0]["is_owner"])
        self.assertTrue(member_a["family_members"][2]["is_pending"])

        solo = by_email["solo@gmail.com"]
        self.assertEqual(solo["family_group_name"], "")
        self.assertIsNone(solo["family_owner_id"])
        self.assertEqual(solo["family_owner_email"], "")
        self.assertEqual(solo["family_members"], [])

    def test_family_role_and_group_filters(self) -> None:
        owners, total_o = self.svc.get_all(family_role="owner")
        self.assertEqual(total_o, 2)
        self.assertEqual({a["email"] for a in owners}, {"owner_a@gmail.com", "owner_b@gmail.com"})

        members, total_m = self.svc.get_all(family_role="member")
        self.assertEqual(total_m, 2)
        self.assertEqual({a["email"] for a in members}, {"member_a@gmail.com", "member_b@gmail.com"})

        pending, total_p = self.svc.get_all(family_role="pending")
        self.assertEqual(total_p, 1)
        self.assertEqual([a["email"] for a in pending], ["pending_a@gmail.com"])

        ungrouped, total_u = self.svc.get_all(family_role="ungrouped")
        self.assertEqual(total_u, 1)
        self.assertEqual([a["email"] for a in ungrouped], ["solo@gmail.com"])

        group_a_items, total_ga = self.svc.get_all(family_group_id=self.group_a.id)
        self.assertEqual(total_ga, 3)
        self.assertEqual(
            {a["email"] for a in group_a_items},
            {"owner_a@gmail.com", "member_a@gmail.com", "pending_a@gmail.com"},
        )

    def test_grouped_view_keeps_family_units_intact_across_pages(self) -> None:
        # 总共 3 个顶层单元：group_a(3人) -> group_b(2人) -> solo(1人)
        p1 = self.svc.get_grouped(page=1, page_size=1)
        self.assertEqual(p1["total"], 6)
        self.assertEqual(p1["unit_total"], 3)
        self.assertEqual(p1["grouped_count"], 2)
        self.assertEqual(p1["ungrouped_count"], 1)
        # 组内必须保持：管理员置顶 -> 已加入成员 -> 待接受成员
        self.assertEqual(
            [a["email"] for a in p1["accounts"]],
            ["owner_a@gmail.com", "member_a@gmail.com", "pending_a@gmail.com"],
        )

        p2 = self.svc.get_grouped(page=2, page_size=1)
        self.assertEqual(
            [a["email"] for a in p2["accounts"]],
            ["owner_b@gmail.com", "member_b@gmail.com"],
        )

        p3 = self.svc.get_grouped(page=3, page_size=1)
        self.assertEqual([a["email"] for a in p3["accounts"]], ["solo@gmail.com"])

    def test_router_list_accounts_supports_grouped_and_family_filters(self) -> None:
        resp = list_accounts(
            family_group_id=self.group_b.id,
            view_mode="grouped",
            svc=self.svc,
        )
        self.assertEqual(resp["total"], 2)
        self.assertEqual(resp["unit_total"], 1)
        self.assertEqual([a["email"] for a in resp["accounts"]], ["owner_b@gmail.com", "member_b@gmail.com"])
