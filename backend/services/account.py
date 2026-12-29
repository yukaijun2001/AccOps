"""账号服务 - 处理账号 CRUD"""
import json
import logging
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime

from sqlalchemy import case, distinct, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload

from models.database import get_db_session
from models.orm import Account, Group, Tag, account_tags_table
from services.group_sync import clear_account_family_state
from services.region import REGION_NONE, REGION_SOURCE_MANUAL, normalize_region_code
from services.totp_guard import normalize_totp_key

logger = logging.getLogger(__name__)

EXPORT_SEPARATOR = "----"
IMPORT_CHUNK_SIZE = 500
# 允许手动设置的账号状态；空字符串表示恢复正常
ACCOUNT_STATUS_NORMAL = ""
ACCOUNT_STATUS_UNUSABLE = "unusable"
ACCOUNT_STATUS_RETIRED = "retired"
ACCOUNT_STATUS_ABANDONED = "abandoned"
MANUAL_ACCOUNT_STATUSES = frozenset({
    ACCOUNT_STATUS_NORMAL,
    ACCOUNT_STATUS_UNUSABLE,
    ACCOUNT_STATUS_RETIRED,
    ACCOUNT_STATUS_ABANDONED,
})
EXPORT_ID_CHUNK_SIZE = 500
EXPORT_YIELD_SIZE = 1000


def _discard_deleted_account_batches(account_ids: Iterable[int]) -> None:
    """账号删除后同步失效关联的批量任务结果，防止旧快照重新出现在前端。"""
    ids = [int(account_id) for account_id in account_ids]
    if not ids:
        return
    try:
        from services.automation.device_signout_batch import device_signout_batch_manager
        from services.automation.password_batch import password_batch_manager

        password_batch_manager.discard_deleted_accounts(ids)
        device_signout_batch_manager.discard_deleted_accounts(ids)
    except Exception as exc:
        # 账号已成功删除；批次缓存清理失败不能反向影响删除结果。
        logger.warning("账号删除后清理批量任务缓存失败: %s", exc)


def format_account_export_line(email: str, password: str, totp_secret: str) -> str:
    """格式化单条账号导出行：邮箱----密码----2FA密钥"""
    return EXPORT_SEPARATOR.join([
        (email or "").strip(),
        password or "",
        normalize_totp_key(totp_secret or ""),
    ])


def update_account_fields(account_id: int, **fields) -> None:
    """单账号字段更新工具（供后台任务/自动化使用）

    会自动更新 updated_at 为当前 UTC 时间。
    """
    with get_db_session() as db:
        account = db.query(Account).filter(Account.id == account_id).first()
        if account:
            for key, value in fields.items():
                setattr(account, key, value)
            account.updated_at = datetime.now(UTC)


class AccountService:
    """账号业务逻辑"""

    def __init__(self, db: Session, crypto=None):
        self.db = db

    def build_group_context(
        self, group_ids: set[int]
    ) -> tuple[dict[int, Group], dict[int, dict]]:
        """批量加载家庭组与成员摘要上下文（常数次 SQL，避免 N+1）"""
        if not group_ids:
            return {}, {}

        groups = self.db.query(Group).filter(Group.id.in_(group_ids)).all()
        group_cache: dict[int, Group] = {g.id: g for g in groups}

        # 一次性查出涉及分组的成员以及主号（防止主号 family_group_id 意外未回填时漏查）
        main_ids = {g.main_account_id for g in groups if g.main_account_id}
        member_filter = Account.family_group_id.in_(group_ids)
        if main_ids:
            member_filter = member_filter | Account.id.in_(main_ids)

        member_rows = (
            self.db.query(
                Account.id,
                Account.email,
                Account.family_group_id,
                Account.is_family_pending,
                Account.region_code,
                Account.region_source,
            )
            .filter(member_filter)
            .all()
        )
        row_by_id = {row.id: row for row in member_rows}

        members_by_gid: dict[int, list] = {gid: [] for gid in group_cache}
        for row in member_rows:
            if row.family_group_id in members_by_gid:
                members_by_gid[row.family_group_id].append(row)

        meta_cache: dict[int, dict] = {}
        for gid, group in group_cache.items():
            owner_row = row_by_id.get(group.main_account_id) if group.main_account_id else None
            raw_members = list(members_by_gid.get(gid, []))
            if owner_row and all(r.id != owner_row.id for r in raw_members):
                raw_members.append(owner_row)

            # 组内排序：管理员置顶 -> 已加入成员 -> 待接受成员 -> 邮箱升序
            raw_members.sort(
                key=lambda r: (
                    0 if r.id == group.main_account_id else (2 if r.is_family_pending else 1),
                    (r.email or "").lower(),
                )
            )
            meta_cache[gid] = {
                "group_name": group.name or "",
                "owner_id": group.main_account_id,
                "owner_email": owner_row.email if owner_row else "",
                "members": [
                    {
                        "id": r.id,
                        "email": r.email,
                        "is_owner": r.id == group.main_account_id,
                        "is_pending": bool(r.is_family_pending),
                        "region_code": (r.region_code or "").upper(),
                        "region_source": r.region_source or "",
                    }
                    for r in raw_members
                ],
            }

        return group_cache, meta_cache

    def _to_dict(
        self,
        account: Account,
        *,
        _group_cache: dict | None = None,
        _group_meta_cache: dict | None = None,
    ) -> dict:
        """ORM 对象转字典

        Args:
            _group_cache: 外部传入的 {group_id: Group} 缓存，避免 N+1 查询。
                          为 None 时回退到单次查询（兼容单条调用）。
            _group_meta_cache: 外部传入的 {group_id: {group_name, owner_id, owner_email, members}} 缓存。
        """
        # 判断是否是家庭组管理员 + 成员数 + 组归属摘要
        is_family_owner = False
        family_member_count = 0
        family_group_name = ""
        family_owner_id: int | None = None
        family_owner_email = ""
        family_members: list[dict] = []

        if account.family_group_id:
            gid = account.family_group_id
            if _group_cache is None or _group_meta_cache is None:
                local_groups, local_meta = self.build_group_context({gid})
                group = (_group_cache or local_groups).get(gid)
                group_meta = (_group_meta_cache or local_meta).get(gid)
            else:
                group = _group_cache.get(gid)
                group_meta = _group_meta_cache.get(gid)
            if group:
                family_member_count = group.member_count or 0
                family_group_name = group.name or ""
                family_owner_id = group.main_account_id
                if group.main_account_id == account.id:
                    is_family_owner = True
            if group_meta:
                family_group_name = group_meta.get("group_name", family_group_name)
                family_owner_id = group_meta.get("owner_id", family_owner_id)
                family_owner_email = group_meta.get("owner_email", "")
                family_members = group_meta.get("members", [])

        totp_changed_at = getattr(account, "totp_secret_changed_at", None)
        totp_secret_norm = normalize_totp_key(account.totp_secret or "")

        return {
            "id": account.id,
            "email": account.email,
            "password": account.password or "",
            "new_password": (account.password or "") if account.password_changed_at else "",
            "password_changed_at": (
                account.password_changed_at.isoformat() if account.password_changed_at else None
            ),
            "recovery_email": account.recovery_email or "",
            # 2FA 密钥统一大写、去空格/连字符，避免 Google setup key 的展示格式带入本地
            "totp_secret": totp_secret_norm,
            "new_totp_secret": totp_secret_norm if totp_changed_at else "",
            "totp_secret_changed_at": totp_changed_at.isoformat() if totp_changed_at else None,
            "family_group_id": account.family_group_id,
            "family_group_name": family_group_name,
            "is_family_owner": is_family_owner,
            "is_family_pending": bool(account.is_family_pending),
            "family_member_count": family_member_count,
            "family_owner_id": family_owner_id,
            "family_owner_email": family_owner_email,
            "family_members": family_members,
            "subscription_status": account.subscription_status or "",
            "subscription_expiry": account.subscription_expiry or "",
            "has_cookies": bool((account.cookies_json or "").strip()),
            "has_oauth_credential": bool(account.oauth_credential_json),
            "validation_url": self._get_validation_url(account.oauth_credential_json),
            "region_code": (account.region_code or "").upper(),
            "region_source": account.region_source or "",
            "region_profile_id": account.region_profile_id or "",
            "region_verified_at": (
                account.region_verified_at.isoformat() if account.region_verified_at else None
            ),
            "recharge_status": account.recharge_status or "",
            "recharge_message": account.recharge_message or "",
            "recharge_checked_at": (
                account.recharge_checked_at.isoformat() if account.recharge_checked_at else None
            ),
            "payment_status": (account.payment_profile.status or "") if account.payment_profile else "",
            "payment_country": (
                (account.payment_profile.country or "").upper() if account.payment_profile else ""
            ),
            "notes": account.notes or "",
            "retired_at": account.retired_at.isoformat() if account.retired_at else None,
            "status": account.status or "",
            "tags": [{"id": t.id, "name": t.name} for t in (account.tags or [])],
            "created_at": account.created_at.isoformat() if account.created_at else None,
            "updated_at": account.updated_at.isoformat() if account.updated_at else None,
        }

    def _get_validation_url(self, oauth_json: str) -> str:
        """从 oauth_credential_json 中提取 validation_url"""
        if not oauth_json:
            return ""
        try:
            cred = json.loads(oauth_json)
            return cred.get("validation_url", "")
        except Exception:
            return ""

    # 允许排序的字段白名单
    SORTABLE_FIELDS = {"email", "created_at", "updated_at"}

    def _build_filtered_query(
        self,
        *,
        search: str = "",
        owner_only: bool = False,
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ):
        query = self.db.query(Account)

        if search:
            # 注: 前后通配 ILIKE 走全表扫描, 不利用 ix_accounts_email_lower 函数索引;
            # 当前数据规模 (本地单用户) 可接受, 数据量上来后可考虑 pg_trgm + GIN 索引。
            like = f"%{search}%"
            query = query.filter(Account.email.ilike(like) | Account.notes.ilike(like))

        role_key = (family_role or "").strip().lower()
        if owner_only and not role_key:
            role_key = "owner"

        owner_id_subquery = self.db.query(Group.main_account_id).filter(
            Group.main_account_id.isnot(None)
        )
        if role_key == "owner":
            # 仅显示家庭组创建者 (main_account_id 指向自己的账号)
            query = query.filter(
                Account.family_group_id.isnot(None),
                Account.id.in_(owner_id_subquery),
            )
        elif role_key == "member":
            # 仅已加入的普通成员（非管理员且非待接受）
            query = query.filter(
                Account.family_group_id.isnot(None),
                ~Account.id.in_(owner_id_subquery),
                (Account.is_family_pending.is_(False)) | (Account.is_family_pending.is_(None)),
            )
        elif role_key == "pending":
            query = query.filter(
                Account.family_group_id.isnot(None),
                Account.is_family_pending.is_(True),
            )
        elif role_key == "ungrouped":
            query = query.filter(Account.family_group_id.is_(None))

        if family_group_id is not None:
            query = query.filter(Account.family_group_id == family_group_id)

        if tag_ids:
            # OR 逻辑: 含任一所选标签即可
            query = (
                query.join(account_tags_table, Account.id == account_tags_table.c.account_id)
                .filter(account_tags_table.c.tag_id.in_(tag_ids))
                .distinct()
            )
        region_key = (region or "").strip().lower()
        if region_key == "us":
            query = query.filter(Account.region_code == "US")
        elif region_key == "non_us":
            query = query.filter(
                Account.region_code.isnot(None),
                Account.region_code.notin_(["", "US", REGION_NONE]),
            )
        elif region_key == "no_profile":
            query = query.filter(Account.region_code == REGION_NONE)
        elif region_key == "need_change":
            query = query.filter(
                Account.region_code.isnot(None),
                Account.region_code.notin_(["", "US"]),
            )
        elif region_key == "unknown":
            query = query.filter(
                (Account.region_code.is_(None)) | (Account.region_code == "")
            )

        return query

    def _normalize_sort(self, sort_by: str = "created_at", sort_order: str = "desc") -> tuple[str, str]:
        """排序字段与方向白名单校验。"""
        if sort_by not in self.SORTABLE_FIELDS:
            sort_by = "created_at"
        if sort_order not in ("asc", "desc"):
            sort_order = "desc"
        return sort_by, sort_order

    def _apply_ordering(self, query, sort_by: str = "created_at", sort_order: str = "desc"):
        # 动态排序（白名单校验防注入）
        sort_by, sort_order = self._normalize_sort(sort_by, sort_order)
        column = getattr(Account, sort_by)
        order_clause = column.desc() if sort_order == "desc" else column.asc()
        return query.order_by(order_clause, Account.id.desc())

    def get_all(
        self,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ) -> tuple[list[dict], int]:
        query = self._build_filtered_query(
            search=search,
            owner_only=owner_only,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        query = self._apply_ordering(query, sort_by=sort_by, sort_order=sort_order)

        total = query.count()
        rows = (
            query.options(selectinload(Account.tags), selectinload(Account.payment_profile))
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        # 一次性查出所有相关 Group 与成员摘要，避免 _to_dict 里 N+1 查询
        group_ids = {r.family_group_id for r in rows if r.family_group_id}
        group_cache, group_meta_cache = self.build_group_context(group_ids)

        return [
            self._to_dict(row, _group_cache=group_cache, _group_meta_cache=group_meta_cache)
            for row in rows
        ], total

    def _load_accounts_with_relations(self, account_ids: list[int]) -> list[Account]:
        """按主键分批水合 Account ORM 对象（含 tags 与 payment_profile）。"""
        if not account_ids:
            return []
        rows: list[Account] = []
        for offset in range(0, len(account_ids), IMPORT_CHUNK_SIZE):
            chunk = account_ids[offset : offset + IMPORT_CHUNK_SIZE]
            rows.extend(
                self.db.query(Account)
                .options(selectinload(Account.tags), selectinload(Account.payment_profile))
                .filter(Account.id.in_(chunk))
                .all()
            )
        return rows

    def get_grouped(
        self,
        search: str = "",
        page: int = 1,
        page_size: int = 20,
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ) -> dict:
        """按家庭组聚拢分页返回账号，确保同一家庭组的管理与成员绝不被分页拆散。

        顶层分页单元 = 每个命中的家庭组（算 1 个单元） + 每个未入组账号（各算 1 个单元）。
        家庭组单元排在前面，未入组账号排在后面，各自内部保持当前排序顺序。
        """
        sort_by, sort_order = self._normalize_sort(sort_by, sort_order)
        sort_col = getattr(Account, sort_by)

        base_query = self._build_filtered_query(
            search=search,
            owner_only=owner_only,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        filtered_subq = base_query.with_entities(
            Account.id.label("id"),
            Account.family_group_id.label("family_group_id"),
            sort_col.label("sort_val"),
        ).subquery()

        stats_row = (
            self.db.query(
                func.count(filtered_subq.c.id),
                func.count(distinct(filtered_subq.c.family_group_id)),
                func.coalesce(
                    func.sum(case((filtered_subq.c.family_group_id.is_(None), 1), else_=0)),
                    0,
                ),
            )
            .one()
        )
        total = int(stats_row[0] or 0)
        grouped_count = int(stats_row[1] or 0)
        ungrouped_count = int(stats_row[2] or 0)
        unit_total = grouped_count + ungrouped_count

        start = max(page - 1, 0) * page_size
        end = start + page_size

        if total == 0 or page_size <= 0 or start >= unit_total:
            return {
                "accounts": [],
                "total": total,
                "page": page,
                "page_size": page_size,
                "unit_total": unit_total,
                "grouped_count": grouped_count,
                "ungrouped_count": ungrouped_count,
            }

        page_group_ids: list[int] = []
        if start < grouped_count:
            group_offset = start
            group_limit = min(end, grouped_count) - start
            order_expr = (
                filtered_subq.c.sort_val.desc()
                if sort_order == "desc"
                else filtered_subq.c.sort_val.asc()
            )
            ranked_subq = (
                self.db.query(
                    filtered_subq.c.family_group_id.label("family_group_id"),
                    filtered_subq.c.sort_val.label("sort_val"),
                    filtered_subq.c.id.label("id"),
                    func.row_number()
                    .over(
                        partition_by=filtered_subq.c.family_group_id,
                        order_by=(order_expr, filtered_subq.c.id.desc()),
                    )
                    .label("rn"),
                )
                .filter(filtered_subq.c.family_group_id.isnot(None))
                .subquery()
            )
            ranked_order_expr = (
                ranked_subq.c.sort_val.desc()
                if sort_order == "desc"
                else ranked_subq.c.sort_val.asc()
            )
            page_group_ids = [
                row[0]
                for row in (
                    self.db.query(ranked_subq.c.family_group_id)
                    .filter(ranked_subq.c.rn == 1)
                    .order_by(ranked_order_expr, ranked_subq.c.id.desc())
                    .offset(group_offset)
                    .limit(group_limit)
                    .all()
                )
            ]

        page_ungrouped_ids: list[int] = []
        if end > grouped_count and ungrouped_count > 0:
            ungrouped_offset = max(start - grouped_count, 0)
            ungrouped_limit = end - max(start, grouped_count)
            ungrouped_order_expr = (
                filtered_subq.c.sort_val.desc()
                if sort_order == "desc"
                else filtered_subq.c.sort_val.asc()
            )
            page_ungrouped_ids = [
                row[0]
                for row in (
                    self.db.query(filtered_subq.c.id)
                    .filter(filtered_subq.c.family_group_id.is_(None))
                    .order_by(ungrouped_order_expr, filtered_subq.c.id.desc())
                    .offset(ungrouped_offset)
                    .limit(ungrouped_limit)
                    .all()
                )
            ]

        group_member_ids: list[int] = []
        if page_group_ids:
            for offset in range(0, len(page_group_ids), IMPORT_CHUNK_SIZE):
                gid_chunk = page_group_ids[offset : offset + IMPORT_CHUNK_SIZE]
                group_member_ids.extend(
                    row[0]
                    for row in (
                        base_query.with_entities(Account.id)
                        .filter(Account.family_group_id.in_(gid_chunk))
                        .all()
                    )
                )

        hydrated_rows = self._load_accounts_with_relations(group_member_ids + page_ungrouped_ids)

        group_buckets: dict[int, list[Account]] = {gid: [] for gid in page_group_ids}
        ungrouped_by_id: dict[int, Account] = {}
        for row in hydrated_rows:
            if row.family_group_id in group_buckets:
                group_buckets[row.family_group_id].append(row)
            else:
                ungrouped_by_id[row.id] = row

        group_cache, group_meta_cache = self.build_group_context(set(page_group_ids))

        serialized: list[dict] = []
        for gid in page_group_ids:
            unit = group_buckets.get(gid, [])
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
                    self._to_dict(
                        row,
                        _group_cache=group_cache,
                        _group_meta_cache=group_meta_cache,
                    )
                )

        for aid in page_ungrouped_ids:
            ungrouped_row = ungrouped_by_id.get(aid)
            if ungrouped_row is not None:
                serialized.append(
                    self._to_dict(
                        ungrouped_row,
                        _group_cache=group_cache,
                        _group_meta_cache=group_meta_cache,
                    )
                )

        return {
            "accounts": serialized,
            "total": total,
            "page": page,
            "page_size": page_size,
            "unit_total": unit_total,
            "grouped_count": grouped_count,
            "ungrouped_count": ungrouped_count,
        }

    @staticmethod
    def _dedup_account_ids(account_ids: list[int]) -> list[int]:
        dedup_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in account_ids:
            aid = int(raw_id)
            if aid not in seen:
                seen.add(aid)
                dedup_ids.append(aid)
        return dedup_ids

    @staticmethod
    def _format_export_row(row) -> dict:
        return {
            "id": row.id,
            "email": (row.email or "").strip(),
            "password": row.password or "",
            "totp_secret": normalize_totp_key(row.totp_secret or ""),
        }

    def _iter_export_by_ids(self, ordered_ids: list[int]) -> Iterator[dict]:
        for offset in range(0, len(ordered_ids), EXPORT_ID_CHUNK_SIZE):
            chunk = ordered_ids[offset : offset + EXPORT_ID_CHUNK_SIZE]
            rows = (
                self.db.query(
                    Account.id,
                    Account.email,
                    Account.password,
                    Account.totp_secret,
                )
                .filter(Account.id.in_(chunk))
                .all()
            )
            by_id = {row.id: row for row in rows}
            for aid in chunk:
                row = by_id.get(aid)
                if row is not None:
                    yield self._format_export_row(row)

    def _build_export_ordered_query(
        self,
        *,
        search: str = "",
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ):
        base_query = self._build_filtered_query(
            search=search,
            owner_only=owner_only,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        ordered_query = self._apply_ordering(
            base_query,
            sort_by=sort_by,
            sort_order=sort_order,
        ).with_entities(
            Account.id,
            Account.email,
            Account.password,
            Account.totp_secret,
            Account.created_at,
            Account.updated_at,
        )
        return base_query, ordered_query

    def iter_for_export(
        self,
        *,
        account_ids: list[int] | None = None,
        search: str = "",
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ) -> Iterator[dict]:
        """流式遍历待导出账号（过滤查询使用 yield_per，勾选 ID 使用分片 IN 查询）。"""
        if account_ids:
            dedup_ids = self._dedup_account_ids(account_ids)
            yield from self._iter_export_by_ids(dedup_ids)
            return

        _base_query, ordered_query = self._build_export_ordered_query(
            search=search,
            owner_only=owner_only,
            sort_by=sort_by,
            sort_order=sort_order,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        for row in ordered_query.yield_per(EXPORT_YIELD_SIZE):
            yield self._format_export_row(row)

    def count_and_iter_for_export(
        self,
        *,
        account_ids: list[int] | None = None,
        search: str = "",
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ) -> tuple[int, str | None, Iterator[dict]]:
        """返回 (总数, 单条时的邮箱或 None, 流式行迭代器)，供 StreamingResponse 使用。"""
        if account_ids:
            dedup_ids = self._dedup_account_ids(account_ids)
            existing_ids: set[int] = set()
            for offset in range(0, len(dedup_ids), EXPORT_ID_CHUNK_SIZE):
                chunk = dedup_ids[offset : offset + EXPORT_ID_CHUNK_SIZE]
                existing_ids.update(
                    row[0]
                    for row in self.db.query(Account.id).filter(Account.id.in_(chunk)).all()
                )
            valid_ids = [aid for aid in dedup_ids if aid in existing_ids]
            total = len(valid_ids)
            if total == 0:
                return 0, None, iter(())
            if total == 1:
                single_rows = list(self._iter_export_by_ids(valid_ids))
                if not single_rows:
                    return 0, None, iter(())
                return 1, single_rows[0]["email"], iter(single_rows)
            return total, None, self._iter_export_by_ids(valid_ids)

        base_query, ordered_query = self._build_export_ordered_query(
            search=search,
            owner_only=owner_only,
            sort_by=sort_by,
            sort_order=sort_order,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        id_subq = base_query.with_entities(Account.id.label("id")).subquery()
        total = int(self.db.query(func.count(id_subq.c.id)).scalar() or 0)
        if total == 0:
            return 0, None, iter(())
        if total == 1:
            row = ordered_query.first()
            if row is None:
                return 0, None, iter(())
            item = self._format_export_row(row)
            return 1, item["email"], iter([item])

        def _iter_filtered() -> Iterator[dict]:
            for row in ordered_query.yield_per(EXPORT_YIELD_SIZE):
                yield self._format_export_row(row)

        return total, None, _iter_filtered()

    def list_for_export(
        self,
        *,
        account_ids: list[int] | None = None,
        search: str = "",
        owner_only: bool = False,
        sort_by: str = "created_at",
        sort_order: str = "desc",
        tag_ids: list[int] | None = None,
        region: str = "",
        family_role: str = "",
        family_group_id: int | None = None,
    ) -> list[dict]:
        """从数据库实时查询待导出的全量账号（不分页，确保密码始终为最新值）。"""
        return list(
            self.iter_for_export(
                account_ids=account_ids,
                search=search,
                owner_only=owner_only,
                sort_by=sort_by,
                sort_order=sort_order,
                tag_ids=tag_ids,
                region=region,
                family_role=family_role,
                family_group_id=family_group_id,
            )
        )

    def get_available(self, search: str = "", limit: int = 200) -> list[dict]:
        """获取可邀请的账号：未在家庭组 + 未废弃/不可用"""
        base_filters = [
            Account.family_group_id.is_(None),
            (Account.status.is_(None)) | (Account.status == ""),
        ]

        query = self.db.query(Account.id, Account.email).filter(*base_filters)
        if search:
            # 同 get_all: 前后通配 ILIKE 不利用索引, 当前规模可接受
            query = query.filter(Account.email.ilike(f"%{search}%"))
        query = query.order_by(Account.email).limit(limit)
        return [{"id": row.id, "email": row.email} for row in query.all()]

    def get_by_id(self, account_id: int) -> dict | None:
        row = self.db.get(Account, account_id)
        return self._to_dict(row) if row else None

    def find_by_email(self, email: str) -> dict | None:
        """通过邮箱查找账号（不区分大小写，走 lower(email) 函数唯一索引）"""
        row = self.db.query(Account).filter(func.lower(Account.email) == email.lower()).first()
        return self._to_dict(row) if row else None

    def find_existing_emails(
        self,
        emails: list[str],
        *,
        chunk_size: int = IMPORT_CHUNK_SIZE,
    ) -> set[str]:
        """批量检查已存在邮箱（不区分大小写，分片走 lower(email) 函数唯一索引）。"""
        normalized = list(
            dict.fromkeys(
                e.strip().lower() for e in emails if e and e.strip()
            )
        )
        if not normalized:
            return set()
        step = max(int(chunk_size), 1)
        existing: set[str] = set()
        for offset in range(0, len(normalized), step):
            chunk = normalized[offset : offset + step]
            rows = (
                self.db.query(func.lower(Account.email))
                .filter(func.lower(Account.email).in_(chunk))
                .all()
            )
            existing.update(row[0] for row in rows if row[0])
        return existing

    def bulk_import(
        self,
        parsed_rows: list[dict],
        *,
        chunk_size: int = IMPORT_CHUNK_SIZE,
        max_details: int | None = None,
    ) -> dict:
        """分片批量导入已解析的账号记录。

        - 批内不区分大小写去重
        - 分片查询库内已有邮箱（走 lower(email) 唯一索引）
        - 分片 add_all + commit；遇到并发 IntegrityError 回滚当前分片并逐条降级插入
        """
        step = max(int(chunk_size), 1)
        success_count = 0
        skipped_count = 0
        failed_count = 0
        failed_details: list[dict] = []
        skipped_details: list[dict] = []
        success_details: list[dict] = []

        def _append_detail(bucket: list[dict], item: dict) -> None:
            if max_details is None or len(bucket) < max_details:
                bucket.append(item)

        if not parsed_rows:
            return {
                "success": 0,
                "skipped": 0,
                "failed": 0,
                "details": [],
            }

        unique_rows: list[dict] = []
        seen_emails: set[str] = set()
        for item in parsed_rows:
            email = (item.get("email") or "").strip()
            if not email:
                failed_count += 1
                _append_detail(
                    failed_details,
                    {"email": "", "status": "failed", "reason": "邮箱为空"},
                )
                continue
            email_key = email.lower()
            if email_key in seen_emails:
                skipped_count += 1
                _append_detail(
                    skipped_details,
                    {"email": email, "status": "skipped", "reason": "导入内容中邮箱重复"},
                )
                continue
            seen_emails.add(email_key)
            unique_rows.append(
                {
                    "email": email,
                    "password": item.get("password", "") or "",
                    "recovery_email": item.get("recovery_email", "") or "",
                    "totp_secret": normalize_totp_key(item.get("totp_secret", "") or ""),
                    "notes": item.get("notes", "") or "",
                }
            )

        existing_emails = self.find_existing_emails(
            [row["email"] for row in unique_rows],
            chunk_size=step,
        )

        to_insert: list[dict] = []
        for row in unique_rows:
            if row["email"].lower() in existing_emails:
                skipped_count += 1
                _append_detail(
                    skipped_details,
                    {"email": row["email"], "status": "skipped", "reason": "邮箱已存在"},
                )
            else:
                to_insert.append(row)

        def _insert_row_by_row(chunk_items: list[dict]) -> None:
            nonlocal success_count, skipped_count, failed_count
            for row in chunk_items:
                single = Account(
                    email=row["email"],
                    password=row["password"],
                    recovery_email=row["recovery_email"],
                    totp_secret=row["totp_secret"],
                    notes=row["notes"],
                )
                try:
                    self.db.add(single)
                    self.db.flush()
                    single_id = single.id
                    self.db.commit()
                    success_count += 1
                    _append_detail(
                        success_details,
                        {"email": row["email"], "status": "success", "id": single_id},
                    )
                except IntegrityError:
                    self.db.rollback()
                    skipped_count += 1
                    _append_detail(
                        skipped_details,
                        {"email": row["email"], "status": "skipped", "reason": "邮箱已存在"},
                    )
                except Exception as exc:
                    self.db.rollback()
                    failed_count += 1
                    _append_detail(
                        failed_details,
                        {"email": row["email"], "status": "failed", "reason": str(exc)},
                    )

        for offset in range(0, len(to_insert), step):
            chunk = to_insert[offset : offset + step]
            models = [
                Account(
                    email=row["email"],
                    password=row["password"],
                    recovery_email=row["recovery_email"],
                    totp_secret=row["totp_secret"],
                    notes=row["notes"],
                )
                for row in chunk
            ]
            try:
                self.db.add_all(models)
                self.db.flush()
                inserted = [
                    (model.id, row["email"])
                    for model, row in zip(models, chunk, strict=True)
                ]
                self.db.commit()
                success_count += len(inserted)
                for account_id, email in inserted:
                    _append_detail(
                        success_details,
                        {"email": email, "status": "success", "id": account_id},
                    )
            except IntegrityError:
                self.db.rollback()
                _insert_row_by_row(chunk)
            except Exception:
                self.db.rollback()
                _insert_row_by_row(chunk)

        combined_details = failed_details + skipped_details + success_details
        if max_details is not None:
            combined_details = combined_details[:max_details]

        return {
            "success": success_count,
            "skipped": skipped_count,
            "failed": failed_count,
            "details": combined_details,
        }

    def batch_update_tags(
        self,
        account_ids: list[int],
        tag_ids: list[int],
        mode: str = "add",
        replace_from_id: int | None = None,
    ) -> int:
        """批量更新账号标签

        mode:
          - add: 追加标签
          - replace: 将 replace_from_id 标签替换为 tag_ids 中的标签
          - remove: 移除指定标签
        """
        accounts = (
            self.db.query(Account)
            .options(selectinload(Account.tags))
            .filter(Account.id.in_(account_ids))
            .all()
        )
        if not accounts:
            return 0
        tags = self._resolve_tags(tag_ids)
        tag_set = set(t.id for t in tags)
        count = 0
        for account in accounts:
            if mode == "replace":
                if replace_from_id and any(t.id == replace_from_id for t in account.tags):
                    remaining = [t for t in account.tags if t.id != replace_from_id]
                    existing_ids = {t.id for t in remaining}
                    account.tags = remaining + [t for t in tags if t.id not in existing_ids]
                    count += 1
            elif mode == "remove":
                before = len(account.tags)
                account.tags = [t for t in account.tags if t.id not in tag_set]
                if len(account.tags) != before:
                    count += 1
            else:
                existing_ids = {t.id for t in account.tags}
                new_tags = [t for t in tags if t.id not in existing_ids]
                if new_tags:
                    account.tags = list(account.tags) + new_tags
                    count += 1
        self.db.commit()
        return count

    def _resolve_tags(self, tag_ids: list[int] | None) -> list[Tag]:
        """根据 tag_ids 列表查出 Tag 对象列表（去重 + 过滤无效 ID）"""
        if not tag_ids:
            return []
        unique_ids = list({int(t) for t in tag_ids if t is not None})
        if not unique_ids:
            return []
        return self.db.query(Tag).filter(Tag.id.in_(unique_ids)).all()

    def create(
        self,
        email: str,
        password: str = "",
        recovery_email: str = "",
        totp_secret: str = "",
        family_group_id: int = None,
        notes: str = "",
        tag_ids: list[int] | None = None,
        region_code: str | None = None,
    ) -> int:
        account = Account(
            email=email,
            password=password,
            recovery_email=recovery_email,
            totp_secret=normalize_totp_key(totp_secret),
            family_group_id=family_group_id,
            notes=notes,
        )
        if region_code is not None:
            norm = normalize_region_code(region_code, allow_none_marker=False)
            if norm:
                account.region_code = norm
                account.region_source = REGION_SOURCE_MANUAL
                account.region_verified_at = datetime.now(UTC)
        if tag_ids is not None:
            account.tags = self._resolve_tags(tag_ids)
        self.db.add(account)
        self.db.commit()
        self.db.refresh(account)
        return account.id

    def update(
        self,
        account_id: int,
        email: str,
        password: str = "",
        recovery_email: str = "",
        totp_secret: str = "",
        family_group_id: int = None,
        notes: str = "",
        tag_ids: list[int] | None = None,
        region_code: str | None = None,
    ):
        account = self.db.get(Account, account_id)
        if not account:
            return

        account.email = email
        account.password = password
        if not password:
            account.password_changed_at = None
        account.recovery_email = recovery_email
        account.totp_secret = normalize_totp_key(totp_secret)
        if not account.totp_secret:
            account.totp_secret_changed_at = None
        # 仅在显式传入时更新，避免编辑账号时意外清空家庭组关联
        if family_group_id is not None:
            account.family_group_id = family_group_id
        account.notes = notes
        # tag_ids 为 None 时保持不动；为列表（含空列表）时全量替换
        if tag_ids is not None:
            account.tags = self._resolve_tags(tag_ids)
        # region_code 仅在显式传入且与原值不同时更新，避免编辑备注把 verified 降级为 manual
        if region_code is not None:
            norm = normalize_region_code(region_code, allow_none_marker=False)
            current_code = (account.region_code or "").upper()
            if norm != current_code:
                if not norm:
                    account.region_code = ""
                    account.region_source = ""
                    account.region_profile_id = ""
                    account.region_verified_at = None
                else:
                    account.region_code = norm
                    account.region_source = REGION_SOURCE_MANUAL
                    account.region_profile_id = ""
                    account.region_verified_at = datetime.now(UTC)
        account.updated_at = datetime.now(UTC)

        self.db.commit()

    def _cleanup_profile_directories(self, profile_ids_by_account: dict[int, list[int]]) -> None:
        """同步清理未运行浏览器磁盘 Profile 目录，防止累积孤儿目录。"""
        if not profile_ids_by_account:
            return
        from services.browser import browser_manager

        for account_id, profile_ids in profile_ids_by_account.items():
            for pid in profile_ids:
                try:
                    if not browser_manager.is_running(pid):
                        browser_manager.delete_profile_data(pid)
                except Exception as exc:
                    logger.warning(
                        "删除账号 %s 后清理 Profile %s 磁盘目录失败: %s",
                        account_id,
                        pid,
                        exc,
                    )

    def delete_many(self, account_ids: list[int]) -> dict[str, list[int]]:
        """原子删除多个账号及其本地关系。

        家庭组的 ``main_account_id`` 是一条反向外键，默认没有
        ``ON DELETE`` 行为。批量删除管理员时，本地家庭组已经没有可用的
        管理员，因此与单账号删除保持一致：一并删除本地分组，并清理其余
        成员的家庭组状态；删除普通成员则保留分组。

        Returns:
            ``deleted_ids`` 按传入顺序返回实际删除的账号 ID；
            ``missing_ids`` 返回不存在或已被删除的账号 ID。
        """
        unique_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in account_ids:
            account_id = int(raw_id)
            if account_id in seen:
                continue
            seen.add(account_id)
            unique_ids.append(account_id)
        if not unique_ids:
            return {"deleted_ids": [], "missing_ids": []}

        accounts = (
            self.db.query(Account)
            .filter(Account.id.in_(unique_ids))
            .all()
        )
        account_by_id = {account.id: account for account in accounts}
        deleted_ids = [account_id for account_id in unique_ids if account_id in account_by_id]
        missing_ids = [account_id for account_id in unique_ids if account_id not in account_by_id]
        if not deleted_ids:
            return {"deleted_ids": [], "missing_ids": missing_ids}

        profile_ids_by_account = {
            account.id: [profile.id for profile in list(account.browser_profiles or [])]
            for account in accounts
        }

        try:
            # 先解除所有待删除账号指向家庭组的关系，避免批量删除管理员时
            # 循环外键阻塞家庭组删除。
            for account in accounts:
                account.family_group_id = None
            self.db.flush()

            owned_groups = (
                self.db.query(Group)
                .filter(Group.main_account_id.in_(deleted_ids))
                .all()
            )
            for group in owned_groups:
                members = (
                    self.db.query(Account)
                    .filter(
                        Account.family_group_id == group.id,
                        ~Account.id.in_(deleted_ids),
                    )
                    .all()
                )
                for member in members:
                    clear_account_family_state(member)

                # 先解除反向外键，再删除本地分组。
                group.main_account_id = None
                self.db.flush()
                self.db.delete(group)

            self.db.flush()
            for account in accounts:
                self.db.delete(account)
            self.db.commit()
        except Exception:
            self.db.rollback()
            raise

        _discard_deleted_account_batches(deleted_ids)
        self._cleanup_profile_directories(profile_ids_by_account)
        return {"deleted_ids": deleted_ids, "missing_ids": missing_ids}

    def delete(self, account_id: int):
        """删除单个账号及其本地关系。

        Returns:
            ``True`` 删除成功，``False`` 表示账号不存在。
        """
        result = self.delete_many([account_id])
        return bool(result["deleted_ids"])

    def mark_unusable(self, account_id: int) -> bool:
        """手动标记账号为「无法使用」"""
        account = self.db.get(Account, account_id)
        if not account:
            return False
        account.status = "unusable"
        account.updated_at = datetime.now(UTC)
        self.db.commit()
        return True

    def mark_abandoned(self, account_id: int) -> bool:
        """自动标记账号为黄色「废弃号」"""
        account = self.db.get(Account, account_id)
        if not account:
            return False
        if account.status != "abandoned":
            account.status = "abandoned"
            account.updated_at = datetime.now(UTC)
            self.db.commit()
        return True

    def clear_status(self, account_id: int) -> bool:
        """清除账号状态标记，恢复正常"""
        account = self.db.get(Account, account_id)
        if not account:
            return False
        account.status = None
        account.updated_at = datetime.now(UTC)
        self.db.commit()
        return True

    def set_status(self, account_id: int, status: str) -> bool:
        """手动设置账号状态。

        ``status`` 取值：""（正常）、unusable（无法使用）、retired（已退组）、
        abandoned（废弃号）。非法取值抛出 ``ValueError``。
        """
        normalized = (status or "").strip().lower()
        if normalized not in MANUAL_ACCOUNT_STATUSES:
            raise ValueError(f"不支持的账号状态: {status!r}")
        account = self.db.get(Account, account_id)
        if not account:
            return False
        now = datetime.now(UTC)
        account.status = normalized or None
        if normalized == ACCOUNT_STATUS_RETIRED:
            if not account.retired_at:
                account.retired_at = now
        elif normalized == ACCOUNT_STATUS_NORMAL:
            account.retired_at = None
        account.updated_at = now
        self.db.commit()
        return True
