"""废弃号识别与状态标记。

Google 的 ``/v3/signin/rejected``（“We couldn't verify it's you”）与普通
reCAPTCHA、密码错误或登录环境受限不同：该页没有可继续的验证入口，命中后
必须立即停止当前账号任务，并持久化标记为 ``abandoned``（前端黄色「废弃号」）。
"""
from __future__ import annotations

import html as html_lib
import logging
import re
from datetime import UTC, datetime
from urllib.parse import urlsplit

logger = logging.getLogger(__name__)

ABANDONED_STATUS = "abandoned"
ABANDONED_ERROR_CODE = "account_abandoned"
ABANDONED_STOP_MESSAGE = (
    "Google 无法确认该账号身份，已判定为废弃号并停止当前任务"
)


class GoogleAccountAbandonedError(RuntimeError):
    """同步重验证链路中用于立即中断当前账号任务的废弃号信号。"""

    def __init__(self, message: str = ABANDONED_STOP_MESSAGE):
        super().__init__(message)

_ABANDONED_TEXT_MARKERS = (
    "we couldn't verify it's you",
    "we could not verify it's you",
)


def _normalize_prose(value: str) -> str:
    text = html_lib.unescape(value or "")
    if "<" in text and ">" in text:
        text = re.sub(r"<[^>]+>", " ", text)
    text = text.translate(
        str.maketrans(
            {
                "\u2018": "'",
                "\u2019": "'",
                "\u02bc": "'",
                "\u00a0": " ",
            }
        )
    )
    return re.sub(r"\s+", " ", text).strip().casefold()


def is_google_account_abandoned(url: str, html: str = "", text: str = "") -> bool:
    """仅精确识别截图中 Google 的账号废弃页，避免误伤普通风控/人机验证。"""
    try:
        parts = urlsplit((url or "").strip())
    except Exception:
        return False
    host = (parts.hostname or "").casefold().rstrip(".")
    path = (parts.path or "").casefold()
    if host != "accounts.google.com":
        return False

    normalized_path = path.rstrip("/")
    if normalized_path.endswith("/signin/rejected"):
        return True

    # 文本只作严格兜底，且必须仍位于 Google 账号登录页；普通
    # “Verify it's you” / reCAPTCHA / “Couldn't sign you in” 都不会命中。
    if "/signin" not in normalized_path and "/challenge" not in normalized_path:
        return False
    haystack = _normalize_prose(text or html)
    return any(marker in haystack for marker in _ABANDONED_TEXT_MARKERS)


def is_account_abandoned_error(value) -> bool:
    """兼容 ErrorCode 枚举、结果对象以及 WebSocket 字符串错误码。"""
    if value is None:
        return False
    if isinstance(value, dict):
        value = value.get("error_code")
    if hasattr(value, "error_code"):
        value = getattr(value, "error_code", None)
    code = getattr(value, "value", value)
    return str(code or "").strip() == ABANDONED_ERROR_CODE


def disable_manual_handoff(result) -> None:
    """废弃号不允许进入远程桌面人工接管或自动续跑。"""
    extra = getattr(result, "extra", None)
    if not isinstance(extra, dict):
        return
    extra["needs_manual"] = False
    for key in ("resume_action", "resume_label"):
        extra.pop(key, None)


def get_account_id_for_profile(profile_id: int | None) -> int | None:
    if profile_id is None:
        return None
    from models.database import get_db_session
    from models.orm import BrowserProfile

    try:
        with get_db_session() as db:
            row = (
                db.query(BrowserProfile.account_id)
                .filter(BrowserProfile.id == profile_id)
                .first()
            )
    except Exception as exc:
        # 单测或数据库短暂不可用时不应把普通操作变成调度异常；真正出现废弃页时
        # 登录/支付检测仍会返回 account_abandoned，并在结果层再次尝试标记。
        logger.debug("查询浏览器关联账号失败 profile=%s: %s", profile_id, exc)
        return None
    if not row:
        return None
    return getattr(row, "account_id", row[0] if isinstance(row, tuple) else None)


def is_account_abandoned(account_id: int | None) -> bool:
    if account_id is None:
        return False
    from models.database import get_db_session
    from models.orm import Account

    try:
        with get_db_session() as db:
            status = (
                db.query(Account.status)
                .filter(Account.id == account_id)
                .scalar()
            )
    except Exception as exc:
        logger.debug("查询账号状态失败 account=%s: %s", account_id, exc)
        return False
    return (status or "") == ABANDONED_STATUS


def is_account_abandoned_by_profile(profile_id: int | None) -> bool:
    return is_account_abandoned(get_account_id_for_profile(profile_id))


def mark_account_abandoned(account_id: int | None) -> bool:
    """幂等标记为黄色「废弃号」；不修改密码、2FA、Cookies 等其他字段。"""
    if account_id is None:
        return False
    from models.database import get_db_session
    from models.orm import Account

    try:
        with get_db_session() as db:
            account = db.query(Account).filter(Account.id == account_id).first()
            if not account:
                return False
            if account.status != ABANDONED_STATUS:
                account.status = ABANDONED_STATUS
                account.updated_at = datetime.now(UTC)
            return True
    except Exception as exc:
        logger.warning("自动标记废弃号失败 account=%s: %s", account_id, exc)
        return False


def mark_account_abandoned_by_profile(profile_id: int | None) -> int | None:
    account_id = get_account_id_for_profile(profile_id)
    if account_id is None or not mark_account_abandoned(account_id):
        return None
    return account_id
