"""账号服务 - 处理账号 CRUD"""
import json
from datetime import UTC, datetime

from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from models.database import get_db_session
from models.orm import Account, Group, Tag, account_tags_table
from services.group_sync import clear_account_family_state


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

    def _to_dict(self, account: Account, *, _group_cache: dict = None) -> dict:
        """ORM 对象转字典

        Args:
            _group_cache: 外部传入的 {group_id: Group} 缓存，避免 N+1 查询。
                          为 None 时回退到单次查询（兼容单条调用）。
        """
        from models.orm import Group

        # 判断是否是家庭组管理员 + 成员数
        is_family_owner = False
        family_member_count = 0
        if account.family_group_id:
            if _group_cache is not None:
                group = _group_cache.get(account.family_group_id)
            else:
                group = self.db.get(Group, account.family_group_id)
            if group:
                family_member_count = group.member_count or 0
                if group.main_account_id == account.id:
                    is_family_owner = True

        return {
            "id": account.id,
            "email": account.email,
            "password": account.password or "",
            "recovery_email": account.recovery_email or "",
            "totp_secret": account.totp_secret or "",
            "family_group_id": account.family_group_id,
            "is_family_owner": is_family_owner,
            "is_family_pending": bool(account.is_family_pending),
            "family_member_count": family_member_count,
            "subscription_status": account.subscription_status or "",
            "subscription_expiry": account.subscription_expiry or "",
            "has_oauth_credential": bool(account.oauth_credential_json),
            "validation_url": self._get_validation_url(account.oauth_credential_json),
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

    def get_all(
        self, search: str = "",
        page: int = 1, page_size: int = 20, owner_only: bool = False,
        sort_by: str = "created_at", sort_order: str = "desc",
        tag_ids: list[int] | None = None,
    ) -> tuple[list[dict], int]:
        from models.orm import Group

        query = self.db.query(Account)

        if search:
            # 注: 前后通配 ILIKE 走全表扫描, 不利用 ix_accounts_email_lower 函数索引;
            # 当前数据规模 (本地单用户) 可接受, 数据量上来后可考虑 pg_trgm + GIN 索引。
            like = f"%{search}%"
            query = query.filter(Account.email.ilike(like) | Account.notes.ilike(like))
        if owner_only:
            # 仅显示家庭组创建者 (main_account_id 指向自己的账号)
            query = query.filter(
                Account.family_group_id.isnot(None),
                Account.id.in_(
                    self.db.query(Group.main_account_id).filter(Group.main_account_id.isnot(None))
                ),
            )
        if tag_ids:
            # OR 逻辑: 含任一所选标签即可
            query = (
                query.join(account_tags_table, Account.id == account_tags_table.c.account_id)
                .filter(account_tags_table.c.tag_id.in_(tag_ids))
                .distinct()
            )

        # 动态排序（白名单校验防注入）
        if sort_by not in self.SORTABLE_FIELDS:
            sort_by = "created_at"
        if sort_order not in ("asc", "desc"):
            sort_order = "desc"
        column = getattr(Account, sort_by)
        order_clause = column.desc() if sort_order == "desc" else column.asc()
        query = query.order_by(order_clause)

        total = query.count()
        rows = (
            query.options(selectinload(Account.tags))
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )

        # 一次性查出所有相关 Group，避免 _to_dict 里 N+1 查询
        group_ids = {r.family_group_id for r in rows if r.family_group_id}
        group_cache: dict = {}
        if group_ids:
            groups = self.db.query(Group).filter(Group.id.in_(group_ids)).all()
            group_cache = {g.id: g for g in groups}

        return [self._to_dict(row, _group_cache=group_cache) for row in rows], total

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
    ) -> int:
        account = Account(
            email=email,
            password=password,
            recovery_email=recovery_email,
            totp_secret=totp_secret,
            family_group_id=family_group_id,
            notes=notes,
        )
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
