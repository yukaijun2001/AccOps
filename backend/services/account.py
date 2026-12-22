"""账号服务 - 处理账号 CRUD"""
import json
import logging
from datetime import UTC, datetime

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from models.database import get_db_session
from models.orm import Account, Group, Tag, account_tags_table
from services.group_sync import clear_account_family_state
from services.region import REGION_NONE, REGION_SOURCE_MANUAL, normalize_region_code

logger = logging.getLogger(__name__)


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

        return {
            "id": account.id,
            "email": account.email,
            "password": account.password or "",
            "recovery_email": account.recovery_email or "",
            "totp_secret": account.totp_secret or "",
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

    def _apply_ordering(self, query, sort_by: str = "created_at", sort_order: str = "desc"):
        # 动态排序（白名单校验防注入）
        if sort_by not in self.SORTABLE_FIELDS:
            sort_by = "created_at"
        if sort_order not in ("asc", "desc"):
            sort_order = "desc"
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
        query = self._build_filtered_query(
            search=search,
            owner_only=owner_only,
            tag_ids=tag_ids,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        query = self._apply_ordering(query, sort_by=sort_by, sort_order=sort_order)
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

        units: list[list[Account]] = [group_buckets[gid] for gid in group_order] + [
            [row] for row in ungrouped_rows
        ]
        unit_total = len(units)
        start = max(page - 1, 0) * page_size
        page_units = units[start : start + page_size]

        page_group_ids = {
            row.family_group_id
            for unit in page_units
            for row in unit
            if row.family_group_id
        }
        group_cache, group_meta_cache = self.build_group_context(page_group_ids)

        serialized: list[dict] = []
        for unit in page_units:
            if len(unit) > 1 and unit[0].family_group_id:
                group = group_cache.get(unit[0].family_group_id)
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

        return {
            "accounts": serialized,
            "total": len(matched_rows),
            "page": page,
            "page_size": page_size,
            "unit_total": unit_total,
            "grouped_count": len(group_order),
            "ungrouped_count": len(ungrouped_rows),
        }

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
            totp_secret=totp_secret,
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
        account.recovery_email = recovery_email
        account.totp_secret = totp_secret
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

    def delete(self, account_id: int):
        """删除账号及其本地关系。

        家庭组的 ``main_account_id`` 是一条反向外键，默认没有
        ``ON DELETE`` 行为。直接删除家庭组管理员会先触发
        ``family_groups_main_account_id_fkey``，导致接口返回 500。
        删除管理员时，本地家庭组已经没有可用的管理员，因此按
        ``GroupService.delete`` 的语义一并删除本地分组，并清理其余
        成员的家庭组状态；删除普通成员则保留分组。

        Returns:
            ``True`` 删除成功，``False`` 表示账号不存在。
        """
        account = self.db.get(Account, account_id)
        if not account:
            return False

        profile_ids = [p.id for p in list(account.browser_profiles or [])]

        # 先处理反向外键，确保删除账号时不会违反
        # family_groups.main_account_id -> accounts.id。
        owned_groups = (
            self.db.query(Group)
            .filter(Group.main_account_id == account_id)
            .all()
        )
        for group in owned_groups:
            members = (
                self.db.query(Account)
                .filter(
                    Account.family_group_id == group.id,
                    Account.id != account_id,
                )
                .all()
            )
            for member in members:
                clear_account_family_state(member)

            # 先解除反向外键，再删除本地分组。
            group.main_account_id = None
            self.db.flush()
            self.db.delete(group)

        # 普通成员或管理员账号都不应再保留指向本地分组的关系。
        account.family_group_id = None
        self.db.flush()
        self.db.delete(account)
        self.db.commit()

        # 同步清理该账号关联的未运行浏览器磁盘 Profile 目录，防止累积孤儿目录
        if profile_ids:
            from services.browser import browser_manager

            for pid in profile_ids:
                try:
                    if not browser_manager.is_running(pid):
                        browser_manager.delete_profile_data(pid)
                except Exception as exc:
                    logger.warning("删除账号 %s 后清理 Profile %s 磁盘目录失败: %s", account_id, pid, exc)
        return True

    def mark_unusable(self, account_id: int) -> bool:
        """手动标记账号为「无法使用」"""
        account = self.db.get(Account, account_id)
        if not account:
            return False
        account.status = "unusable"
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
