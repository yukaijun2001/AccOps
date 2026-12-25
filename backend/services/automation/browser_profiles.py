"""账号浏览器配置的共享辅助函数。"""
from __future__ import annotations

from sqlalchemy.orm import joinedload

from models.database import get_db_session
from models.orm import Account, BrowserProfile
from services.browser import browser_manager


def ensure_account_browser_profile(account_id: int) -> tuple[BrowserProfile, bool]:
    """查找或创建账号关联的浏览器配置，返回 (detached BrowserProfile, was_running)。"""
    with get_db_session() as db:
        profiles = (
            db.query(BrowserProfile)
            .options(joinedload(BrowserProfile.account))
            .filter(BrowserProfile.account_id == account_id)
            .all()
        )
        profile = None
        for candidate in profiles:
            if browser_manager.is_running(candidate.id):
                profile = candidate
                break
        if profile is None and profiles:
            profile = profiles[-1]
        if profile is None:
            account = db.query(Account).filter(Account.id == account_id).first()
            profile = BrowserProfile(
                name=account.email if account else str(account_id),
                account_id=account_id,
            )
            db.add(profile)
            db.commit()
            db.refresh(profile)
            profile = (
                db.query(BrowserProfile)
                .options(joinedload(BrowserProfile.account))
                .filter(BrowserProfile.id == profile.id)
                .first()
            )
        _ = profile.account
        db.expunge_all()
        return profile, browser_manager.is_running(profile.id)


def get_browser_profile(profile_id: int) -> BrowserProfile | None:
    """按 profile id 读取带账号关系的 detached 配置，供浏览器启动使用。"""
    with get_db_session() as db:
        profile = (
            db.query(BrowserProfile)
            .options(joinedload(BrowserProfile.account))
            .filter(BrowserProfile.id == profile_id)
            .first()
        )
        if profile is None:
            return None
        _ = profile.account
        db.expunge_all()
        return profile
