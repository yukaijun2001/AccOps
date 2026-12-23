"""大规模账号分组查询、分片批量导入与流式导出测试。"""
from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import selectinload, sessionmaker
from sqlalchemy.pool import StaticPool

from deps import create_access_token, get_account_service
from models.orm import Account, Base, Group, PaymentProfile, Tag
from routers import accounts as accounts_router
from routers.accounts import MAX_IMPORT_DETAILS, MAX_IMPORT_LINES
from services import account as account_service_mod
from services.account import AccountService, update_account_fields


@pytest.fixture
def scale_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def fake_get_db_session():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(account_service_mod, "get_db_session", fake_get_db_session)

    app = FastAPI()
    app.include_router(accounts_router.router, prefix="/api/v1")

    def override_service():
        db = SessionLocal()
        try:
            yield AccountService(db)
        finally:
            db.close()

    app.dependency_overrides[get_account_service] = override_service

    token = create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {token}"}

    yield app, engine, SessionLocal, headers

    engine.dispose()


def _reference_get_grouped(
    svc: AccountService,
    *,
    search: str = "",
    owner_only: bool = False,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    tag_ids: list[int] | None = None,
    region: str = "",
    family_role: str = "",
    family_group_id: int | None = None,
) -> dict:
    """与原全量加载实现完全等价的对照参考函数，用于验证 SQL 分页一致性。"""
    query = svc._build_filtered_query(
        search=search,
        owner_only=owner_only,
        tag_ids=tag_ids,
        region=region,
        family_role=family_role,
        family_group_id=family_group_id,
    )
    query = svc._apply_ordering(query, sort_by=sort_by, sort_order=sort_order)
    matched_rows = (
        query.options(selectinload(Account.tags), selectinload(Account.payment_profile))
        .all()
    )

    group_buckets: dict[int, list[Account]] = {}
    group_order: list[int] = []
    ungrouped_rows: list[Account] = []
    for row in matched_rows:
        if row.family_group_id:
            if row.family_group_id not in group_buckets:
                group_buckets[row.family_group_id] = []
                group_order.append(row.family_group_id)
            group_buckets[row.family_group_id].append(row)
        else:
            ungrouped_rows.append(row)

    group_cache, group_meta_cache = svc.build_group_context(set(group_order))
    serialized: list[dict] = []
    for gid in group_order:
        unit = group_buckets[gid]
        if len(unit) > 1:
            group = group_cache.get(gid)
            owner_id = group.main_account_id if group else None
            unit = sorted(
                unit,
                key=lambda r: (
                    0 if r.id == owner_id else (2 if r.is_family_pending else 1),
                    (r.email or "").lower(),
                ),
            )
        for row in unit:
            serialized.append(
                svc._to_dict(row, _group_cache=group_cache, _group_meta_cache=group_meta_cache)
            )
    for row in ungrouped_rows:
        serialized.append(
            svc._to_dict(row, _group_cache=group_cache, _group_meta_cache=group_meta_cache)
        )

    return {
        "accounts": serialized,
        "total": len(matched_rows),
        "unit_total": len(group_order) + len(ungrouped_rows),
        "grouped_count": len(group_order),
        "ungrouped_count": len(ungrouped_rows),
    }


def _seed_grouped_dataset(db) -> dict:
    """构造 25 个家庭组（85 个组内账号）+ 40 个未入组账号 = 125 个账号。"""
    base_time = datetime(2026, 4, 1, 8, 0, tzinfo=UTC)
    tag_vip = Tag(name="VIP")
    tag_us = Tag(name="US-TAG")
    tag_extra = Tag(name="EXTRA")
    db.add_all([tag_vip, tag_us, tag_extra])
    db.flush()

    groups: list[Group] = []
    for g_idx in range(25):
        grp = Group(name=f"家庭组{g_idx:02d}", member_count=3 + (g_idx % 2))
        groups.append(grp)
    db.add_all(groups)
    db.flush()

    regions = ["US", "JP", "VN", "", "NONE"]
    all_accounts: list[Account] = []
    owners_by_gid: dict[int, Account] = {}

    for g_idx, grp in enumerate(groups):
        # 刻意为相邻组制造相同时间戳以测试同值 tie-breaking
        tied_created = base_time + timedelta(minutes=(g_idx // 3) * 10)
        tied_updated = base_time + timedelta(minutes=((24 - g_idx) // 3) * 10)

        owner = Account(
            email=f"grp{g_idx:02d}_owner@gmail.com",
            password=f"pwd_o_{g_idx}",
            family_group_id=grp.id,
            region_code="US" if g_idx % 2 == 0 else "JP",
            region_source="verified",
            notes=f"note-grp-{g_idx:02d}",
            created_at=tied_created,
            updated_at=tied_updated + timedelta(seconds=1),
        )
        member1 = Account(
            email=f"grp{g_idx:02d}_b_member@gmail.com",
            password=f"pwd_m1_{g_idx}",
            family_group_id=grp.id,
            region_code=regions[g_idx % len(regions)],
            region_source="manual" if regions[g_idx % len(regions)] else "",
            notes=f"note-grp-{g_idx:02d}",
            created_at=tied_created + timedelta(seconds=30 if g_idx % 2 == 0 else 0),
            updated_at=tied_updated,
        )
        member2 = Account(
            email=f"grp{g_idx:02d}_a_member@gmail.com",
            password=f"pwd_m2_{g_idx}",
            family_group_id=grp.id,
            is_family_pending=(g_idx % 3 == 0),
            region_code="US" if g_idx % 4 == 0 else "VN",
            region_source="verified",
            created_at=tied_created + timedelta(seconds=60 if g_idx % 5 == 0 else 0),
            updated_at=tied_updated + timedelta(seconds=5 if g_idx % 4 == 0 else 0),
        )
        group_members = [owner, member1, member2]
        if g_idx % 2 == 1:
            pending_extra = Account(
                email=f"grp{g_idx:02d}_pending@gmail.com",
                password=f"pwd_p_{g_idx}",
                family_group_id=grp.id,
                is_family_pending=True,
                region_code="US",
                region_source="verified",
                created_at=tied_created + timedelta(minutes=2),
                updated_at=tied_updated + timedelta(minutes=1),
            )
            group_members.append(pending_extra)

        # 为部分账号挂多标签，验证 tag_ids OR 联表去重
        if g_idx % 3 == 0:
            owner.tags = [tag_vip, tag_us]
            member1.tags = [tag_us]
        elif g_idx % 3 == 1:
            member2.tags = [tag_vip]
        else:
            owner.tags = [tag_extra]

        owners_by_gid[grp.id] = owner
        all_accounts.extend(group_members)

    for u_idx in range(40):
        solo = Account(
            email=f"solo{u_idx:02d}@gmail.com",
            password=f"pwd_u_{u_idx}",
            family_group_id=None,
            region_code=regions[u_idx % len(regions)],
            region_source="verified" if regions[u_idx % len(regions)] else "",
            notes=f"solo-note-{u_idx:02d}",
            created_at=base_time + timedelta(minutes=(u_idx // 4) * 7),
            updated_at=base_time + timedelta(minutes=((39 - u_idx) // 4) * 7),
        )
        if u_idx % 4 == 0:
            solo.tags = [tag_vip, tag_us]
        elif u_idx % 4 == 1:
            solo.tags = [tag_vip]
        all_accounts.append(solo)

    db.add_all(all_accounts)
    db.flush()

    for grp in groups:
        grp.main_account_id = owners_by_gid[grp.id].id

    # 为部分账号添加 PaymentProfile 验证 selectinload 生效
    for acc in all_accounts[:10]:
        db.add(
            PaymentProfile(
                account_id=acc.id,
                country="US",
                cardholder_name="Test User",
                address_line1="123 Main St",
                city="Austin",
                state="TX",
                postal_code="78701",
                expiry_month=12,
                expiry_year=2028,
                status="verified",
            )
        )

    db.commit()
    return {
        "groups": groups,
        "tag_vip_id": tag_vip.id,
        "tag_us_id": tag_us.id,
        "total_accounts": len(all_accounts),
    }


# ---------------------------------------------------------------------------
# Track A.1: get_grouped() SQL 分页正确性与无全表 ORM 加载验证
# ---------------------------------------------------------------------------


def test_grouped_sql_pagination_matches_reference_across_sorts_and_filters(scale_env):
    """125 条账号（25 家庭组 + 40 未入组）在多种排序与筛选下，分页拼接结果与全量对照完全一致。"""
    _app, _engine, SessionLocal, _headers = scale_env

    with SessionLocal() as db:
        meta = _seed_grouped_dataset(db)
        assert meta["total_accounts"] > 120

    scenarios = [
        {"sort_by": "created_at", "sort_order": "desc", "page_size": 7},
        {"sort_by": "created_at", "sort_order": "asc", "page_size": 6},
        {"sort_by": "updated_at", "sort_order": "desc", "page_size": 10},
        {"sort_by": "updated_at", "sort_order": "asc", "page_size": 9},
        {"sort_by": "email", "sort_order": "asc", "page_size": 8},
        {"sort_by": "email", "sort_order": "desc", "page_size": 8},
        {"tag_ids": [meta["tag_vip_id"], meta["tag_us_id"]], "sort_by": "created_at", "sort_order": "desc", "page_size": 5},
        {"region": "us", "sort_by": "email", "sort_order": "asc", "page_size": 6},
        {"region": "non_us", "sort_by": "created_at", "sort_order": "desc", "page_size": 4},
        {"family_role": "owner", "sort_by": "created_at", "sort_order": "desc", "page_size": 6},
        {"family_role": "member", "sort_by": "email", "sort_order": "asc", "page_size": 6},
        {"family_role": "pending", "sort_by": "updated_at", "sort_order": "desc", "page_size": 5},
        {"family_role": "ungrouped", "sort_by": "email", "sort_order": "desc", "page_size": 12},
        {"search": "grp05", "sort_by": "created_at", "sort_order": "desc", "page_size": 5},
    ]

    with SessionLocal() as db:
        svc = AccountService(db)
        for kwargs in scenarios:
            page_size = kwargs.pop("page_size")
            expected = _reference_get_grouped(svc, **kwargs)

            collected: list[dict] = []
            total_pages = max((expected["unit_total"] + page_size - 1) // page_size, 1)
            for page in range(1, total_pages + 1):
                res = svc.get_grouped(page=page, page_size=page_size, **kwargs)
                assert res["total"] == expected["total"]
                assert res["unit_total"] == expected["unit_total"]
                assert res["grouped_count"] == expected["grouped_count"]
                assert res["ungrouped_count"] == expected["ungrouped_count"]
                assert res["page"] == page
                assert res["page_size"] == page_size
                collected.extend(res["accounts"])

            assert collected == expected["accounts"], f"Mismatch for scenario {kwargs}"

            # 超出最后一页返回空列表但保留准确统计
            overflow = svc.get_grouped(page=total_pages + 5, page_size=page_size, **kwargs)
            assert overflow["accounts"] == []
            assert overflow["total"] == expected["total"]
            assert overflow["unit_total"] == expected["unit_total"]
            assert overflow["grouped_count"] == expected["grouped_count"]
            assert overflow["ungrouped_count"] == expected["ungrouped_count"]


def test_grouped_tie_break_on_sort_asc_uses_winning_row_id(scale_env):
    """当两组最小排序值相等时，asc 排序必须按命中最前行的 id DESC 决胜，而非整组 MAX(id)。"""
    _app, _engine, SessionLocal, _headers = scale_env
    t_early = datetime(2026, 4, 1, 10, 0, tzinfo=UTC)
    t_late = datetime(2026, 4, 2, 10, 0, tzinfo=UTC)

    with SessionLocal() as db:
        g1 = Group(name="G1", member_count=2)
        g2 = Group(name="G2", member_count=2)
        db.add_all([g1, g2])
        db.flush()

        # G1: 最早行 id 较小 (id=1)，另一行 id 很大 (id=4)
        # G2: 最早行 id 较大 (id=2)，另一行 id 较小 (id=3)
        a1 = Account(email="g1_early@gmail.com", family_group_id=g1.id, created_at=t_early)
        a2 = Account(email="g2_early@gmail.com", family_group_id=g2.id, created_at=t_early)
        a3 = Account(email="g2_late@gmail.com", family_group_id=g2.id, created_at=t_late)
        a4 = Account(email="g1_late@gmail.com", family_group_id=g1.id, created_at=t_late)
        db.add_all([a1, a2, a3, a4])
        db.flush()
        g1.main_account_id = a1.id
        g2.main_account_id = a2.id
        db.commit()

        svc = AccountService(db)
        res = svc.get_grouped(page=1, page_size=1, sort_by="created_at", sort_order="asc")
        # (created_at ASC, id DESC) 下最先行是 a2 (G2)，因此第 1 页必须是 G2
        assert {a["email"] for a in res["accounts"]} == {"g2_early@gmail.com", "g2_late@gmail.com"}


def test_grouped_does_not_hydrate_full_table_orm(scale_env):
    """验证 get_grouped 只水合当前页命中的 Account ORM 实例，不发生全表 .all() ORM 加载。"""
    _app, engine, SessionLocal, _headers = scale_env

    with SessionLocal() as db:
        meta = _seed_grouped_dataset(db)
        total_accounts = meta["total_accounts"]
        assert total_accounts == 127

    loaded_account_ids: list[int] = []
    executed_sql: list[str] = []

    def on_account_load(target, _context):
        loaded_account_ids.append(target.id)

    def on_before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        executed_sql.append(statement)

    event.listen(Account, "load", on_account_load)
    event.listen(engine, "before_cursor_execute", on_before_execute)
    try:
        # 1. 第 2 页（每页 5 个家庭组，仅约 15-20 条账号）
        with SessionLocal() as db:
            svc = AccountService(db)
            page2 = svc.get_grouped(page=2, page_size=5)
            assert page2["total"] == 127
            assert page2["grouped_count"] == 25
            assert page2["ungrouped_count"] == 40
            assert page2["unit_total"] == 65
            assert len(loaded_account_ids) == len(page2["accounts"])
            assert len(loaded_account_ids) < 25  # 远小于全表 127 条

            # 涉及密码/cookies 等完整字段的 SELECT 必须带主键 IN 过滤
            full_row_queries = [
                sql for sql in executed_sql if "accounts.cookies_json" in sql
            ]
            assert len(full_row_queries) == 1
            assert "accounts.id IN (" in full_row_queries[0]

        # 2. 纯未入组页（第 7 页，units 30..34，不含任何家庭组）
        loaded_account_ids.clear()
        executed_sql.clear()
        with SessionLocal() as db:
            svc = AccountService(db)
            page7 = svc.get_grouped(page=7, page_size=5)
            assert len(page7["accounts"]) == 5
            assert all(a["family_group_id"] is None for a in page7["accounts"])
            assert len(loaded_account_ids) == 5
            assert not any("family_groups" in sql for sql in executed_sql)
    finally:
        event.remove(Account, "load", on_account_load)
        event.remove(engine, "before_cursor_execute", on_before_execute)


# ---------------------------------------------------------------------------
# Track A.2: POST /accounts/import 批量分片导入优化验证
# ---------------------------------------------------------------------------


def test_import_multi_chunk_over_500_lines_and_bounded_sql(scale_env):
    """导入 >500 条账号（1205 条）按 500 分片执行，SQL 次数保持常数级，details 截断至 200。"""
    app, engine, SessionLocal, headers = scale_env

    total_count = 1205
    lines = [
        f"bulk_{i:04d}@gmail.com----Pass{i:04d}----rec_{i:04d}@gmail.com----JBSWY3DPEHPK3PXP"
        for i in range(total_count)
    ]
    payload_text = "\n".join(lines)

    sql_statements: list[str] = []
    commit_count = 0

    def on_before_execute(_conn, _cursor, statement, _parameters, _context, _executemany):
        sql_statements.append(statement)

    def on_after_commit(_session):
        nonlocal commit_count
        commit_count += 1

    event.listen(engine, "before_cursor_execute", on_before_execute)
    event.listen(SessionLocal, "after_commit", on_after_commit)
    try:
        with TestClient(app) as client:
            resp = client.post(
                "/api/v1/accounts/import",
                json={"text": payload_text, "notes": "batch-scale"},
                headers=headers,
            )
    finally:
        event.remove(engine, "before_cursor_execute", on_before_execute)
        event.remove(SessionLocal, "after_commit", on_after_commit)

    assert resp.status_code == 201
    data = resp.json()
    assert data["success"] == total_count
    assert data["skipped"] == 0
    assert data["failed"] == 0
    assert data["total_lines"] == total_count
    assert data["details_truncated"] is True
    assert len(data["details"]) == MAX_IMPORT_DETAILS
    assert data["message"] == f"导入完成: 成功 {total_count}, 跳过 0, 失败 0"
    # 分片查重仅 3 次 SELECT（无逐条 find_by_email，也无 commit 后懒加载 SELECT），且仅 3 次分片提交
    select_queries = [s for s in sql_statements if s.lstrip().upper().startswith("SELECT")]
    assert len(select_queries) == 3
    assert commit_count == 3

    with SessionLocal() as db:
        assert db.query(Account).count() == total_count
        sample = db.query(Account).filter(Account.email == "bulk_1204@gmail.com").first()
        assert sample is not None
        assert sample.password == "Pass1204"
        assert sample.recovery_email == "rec_1204@gmail.com"
        assert sample.totp_secret == "JBSWY3DPEHPK3PXP"
        assert sample.notes == "batch-scale"


def test_import_dedup_existing_parse_errors_and_details_cap(scale_env):
    """验证批内不区分大小写去重、库内不区分大小写去重、解析失败以及 details 优先保留失败与跳过项。"""
    app, _engine, SessionLocal, headers = scale_env

    with SessionLocal() as db:
        svc = AccountService(db)
        svc.create(email="ExistingOne@Gmail.com", password="old1")
        svc.create(email="existingTwo@gmail.com", password="old2")

    lines: list[str] = [
        "----missing_email_1",
        "----missing_email_2",
        "----missing_email_3",
        "existingone@gmail.com----p1",
        "EXISTINGTWO@GMAIL.COM----p2",
        "BatchDup@Gmail.com----firstpass",
        "batchdup@gmail.com----secondpass",
        "BATCHDUP@GMAIL.COM----thirdpass",
    ]
    # 再补充 240 条有效新账号，使总行数 = 248 > 200
    lines.extend(f"valid_{i:03d}@gmail.com----ValidPass{i:03d}" for i in range(240))

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/accounts/import",
            json={"text": "\n".join(lines)},
            headers=headers,
        )

    assert resp.status_code == 201
    data = resp.json()
    assert data["total_lines"] == 248
    assert data["failed"] == 3
    assert data["skipped"] == 4  # 2 条库内重复 + 2 条批内重复
    assert data["success"] == 241  # BatchDup 首次 + 240 条新账号
    assert data["details_truncated"] is True
    assert len(data["details"]) == MAX_IMPORT_DETAILS

    failed_entries = [d for d in data["details"] if d["status"] == "failed"]
    skipped_entries = [d for d in data["details"] if d["status"] == "skipped"]
    success_entries = [d for d in data["details"] if d["status"] == "success"]
    assert len(failed_entries) == 3
    assert len(skipped_entries) == 4
    assert len(success_entries) == MAX_IMPORT_DETAILS - 7

    skipped_reasons = {d["email"]: d["reason"] for d in skipped_entries}
    assert skipped_reasons["existingone@gmail.com"] == "邮箱已存在"
    assert skipped_reasons["EXISTINGTWO@GMAIL.COM"] == "邮箱已存在"
    assert skipped_reasons["batchdup@gmail.com"] == "导入内容中邮箱重复"
    assert skipped_reasons["BATCHDUP@GMAIL.COM"] == "导入内容中邮箱重复"

    # 小批量（<=200 条）不截断
    with TestClient(app) as client:
        small_resp = client.post(
            "/api/v1/accounts/import",
            json={"text": "small1@gmail.com----p1\nsmall2@gmail.com----p2"},
            headers=headers,
        )
    assert small_resp.status_code == 201
    small_data = small_resp.json()
    assert small_data["total_lines"] == 2
    assert small_data["details_truncated"] is False
    assert len(small_data["details"]) == 2


def test_import_rejects_exceeding_max_lines(scale_env):
    """超过 5000 条非空行时返回 HTTP 400 并给出明确中文提示。"""
    app, _engine, _SessionLocal, headers = scale_env
    too_many = "\n".join(f"u{i}@gmail.com----p{i}" for i in range(MAX_IMPORT_LINES + 1))

    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/accounts/import",
            json={"text": too_many},
            headers=headers,
        )

    assert resp.status_code == 400
    assert resp.json()["detail"] == (
        f"单次最多导入 {MAX_IMPORT_LINES} 条账号，当前 {MAX_IMPORT_LINES + 1} 条，请分批导入"
    )


def test_bulk_import_integrity_error_chunk_fallback(scale_env, monkeypatch):
    """并发写入导致分片触发 IntegrityError 时，回滚当前分片并逐条降级插入，有效行仍成功落库。"""
    _app, _engine, SessionLocal, _headers = scale_env

    with SessionLocal() as db:
        svc = AccountService(db)
        svc.create(email="race_conflict@gmail.com", password="existing")

    with SessionLocal() as db:
        svc = AccountService(db)
        # 模拟并发竞态：预查重未发现该邮箱，但提交分片时唯一索引冲突
        monkeypatch.setattr(svc, "find_existing_emails", lambda emails, chunk_size=500: set())

        rows = [{"email": f"race_ok_{i}@gmail.com", "password": f"p{i}"} for i in range(4)]
        rows.append({"email": "RACE_CONFLICT@gmail.com", "password": "dup"})
        rows.extend({"email": f"race_chunk2_{i}@gmail.com", "password": f"q{i}"} for i in range(5))

        result = svc.bulk_import(rows, chunk_size=5)

    assert result["success"] == 9
    assert result["skipped"] == 1
    assert result["failed"] == 0
    skipped = [d for d in result["details"] if d["status"] == "skipped"]
    assert skipped == [{"email": "RACE_CONFLICT@gmail.com", "status": "skipped", "reason": "邮箱已存在"}]

    with SessionLocal() as db:
        assert db.query(Account).count() == 10


# ---------------------------------------------------------------------------
# Track A.3: GET /accounts/export 流式导出验证
# ---------------------------------------------------------------------------


def test_export_streaming_txt_over_1200_accounts_and_no_trailing_newline(scale_env):
    """超过 1200 条账号跨 yield_per(1000) 与流分块边界导出，格式精确且无多余尾随换行。"""
    app, _engine, SessionLocal, headers = scale_env
    total_accounts = 1250

    with SessionLocal() as db:
        svc = AccountService(db)
        svc.bulk_import(
            [
                {
                    "email": f"stream_{i:04d}@gmail.com",
                    "password": f"StreamPwd{i:04d}",
                    "totp_secret": f"TOTP{i:04d}SECRET" if i % 2 == 0 else "",
                }
                for i in range(total_accounts)
            ],
            chunk_size=500,
        )

    with TestClient(app) as client:
        resp = client.get(
            "/api/v1/accounts/export?sort_by=email&sort_order=asc",
            headers=headers,
        )

    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.headers["x-export-count"] == str(total_accounts)
    assert resp.headers["cache-control"] == "no-store"
    assert f"accounts-all-{total_accounts}-" in resp.headers["content-disposition"]
    assert not resp.text.endswith("\n")

    lines = resp.text.split("\n")
    assert len(lines) == total_accounts
    assert lines[0] == "stream_0000@gmail.com----StreamPwd0000----TOTP0000SECRET"
    assert lines[1] == "stream_0001@gmail.com----StreamPwd0001----"
    assert lines[-1] == "stream_1249@gmail.com----StreamPwd1249----"


def test_export_streaming_chunked_account_ids_preserves_order(scale_env):
    """勾选超过 500 个 account_ids 时分片 IN 查询并严格保持勾选顺序（自动忽略无效与重复 ID）。"""
    app, _engine, SessionLocal, headers = scale_env

    with SessionLocal() as db:
        svc = AccountService(db)
        res = svc.bulk_import(
            [{"email": f"pick_{i:04d}@gmail.com", "password": f"P{i:04d}"} for i in range(650)],
            chunk_size=500,
        )
        all_ids = [d["id"] for d in res["details"] if d["status"] == "success"]

    # 倒序 + 重复 ID + 不存在 ID
    reversed_ids = list(reversed(all_ids))
    query_ids = [999999] + reversed_ids[:10] + [reversed_ids[0]] + reversed_ids[10:] + [888888]

    with TestClient(app) as client:
        resp = client.get(
            f"/api/v1/accounts/export?account_ids={','.join(str(i) for i in query_ids)}",
            headers=headers,
        )

    assert resp.status_code == 200
    assert resp.headers["x-export-count"] == "650"
    assert "accounts-650-" in resp.headers["content-disposition"]
    assert not resp.text.endswith("\n")
    lines = resp.text.split("\n")
    assert len(lines) == 650
    assert lines[0] == "pick_0649@gmail.com----P0649----"
    assert lines[-1] == "pick_0000@gmail.com----P0000----"


def test_export_streaming_single_subset_filename_modified_password_and_empty(scale_env):
    """验证空库流式导出、单账号子集文件名、以及改密后实时导出最新密码与 JSON 格式兼容性。"""
    app, _engine, SessionLocal, headers = scale_env

    # 1. 空库导出
    with TestClient(app) as client:
        empty_resp = client.get("/api/v1/accounts/export", headers=headers)
    assert empty_resp.status_code == 200
    assert empty_resp.text == ""
    assert empty_resp.headers["x-export-count"] == "0"
    assert empty_resp.headers["cache-control"] == "no-store"

    # 2. 创建并改密
    with SessionLocal() as db:
        svc = AccountService(db)
        id1 = svc.create(email="single_target@gmail.com", password="OldPassword1", totp_secret="SECRET111111")
        id2 = svc.create(email="other_user@gmail.com", password="OldPassword2", totp_secret="")

    update_account_fields(id1, password="NewPassword1")
    with SessionLocal() as db:
        AccountService(db).update(
            account_id=id2,
            email="other_user@gmail.com",
            password="NewPassword2",
            totp_secret="",
        )

    with TestClient(app) as client:
        # 按 account_ids 单条导出 -> account-{email}-{ts}.txt
        single_id_resp = client.get(f"/api/v1/accounts/export?account_ids={id1}", headers=headers)
        assert single_id_resp.status_code == 200
        assert single_id_resp.headers["x-export-count"] == "1"
        assert "account-single_target@gmail.com-" in single_id_resp.headers["content-disposition"]
        assert single_id_resp.text == "single_target@gmail.com----NewPassword1----SECRET111111"

        # 按搜索条件单条命中导出 -> 同样使用单账号文件名
        single_search_resp = client.get(
            "/api/v1/accounts/export?search=other_user",
            headers=headers,
        )
        assert single_search_resp.status_code == 200
        assert single_search_resp.headers["x-export-count"] == "1"
        assert "account-other_user@gmail.com-" in single_search_resp.headers["content-disposition"]
        assert single_search_resp.text == "other_user@gmail.com----NewPassword2----"

        # format=json 仍返回 JSONResponse 与原结构
        json_resp = client.get("/api/v1/accounts/export?format=json", headers=headers)
        assert json_resp.status_code == 200
        assert json_resp.headers["cache-control"] == "no-store"
        payload = json_resp.json()
        assert payload["total"] == 2
        by_email = {item["email"]: item for item in payload["accounts"]}
        assert by_email["single_target@gmail.com"]["password"] == "NewPassword1"
        assert by_email["other_user@gmail.com"]["password"] == "NewPassword2"
