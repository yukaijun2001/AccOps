"""账号地区（Google Payments 国家/地区）管理与纯 HTTP 实测服务。

原则：
- 地区状态独立于 payment_profiles（改区绑卡草稿），原生美区号无需填卡即可记录为 US。
- 来源只认可两类：
  - ``verified``：纯 HTTP 实测或改区流程在 Google Payments 实测确认；
  - ``manual``：用户手动标记。
  不做同组自动推断。
"""
from __future__ import annotations

import json
import logging
import re
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from sqlalchemy.orm import Session

from models.database import get_db_session
from models.orm import Account, BrowserProfile
from services.payments_api import (
    PaymentsRegionProbeResult,
    fetch_payments_region_by_cookies,
    format_payments_profile_id,
)

logger = logging.getLogger(__name__)

REGION_NONE = "NONE"
REGION_SOURCE_VERIFIED = "verified"
REGION_SOURCE_MANUAL = "manual"
VALID_REGION_SOURCES = frozenset({"", REGION_SOURCE_VERIFIED, REGION_SOURCE_MANUAL})
_ISO2_RE = re.compile(r"^[A-Z]{2}$")


def normalize_region_code(value: str | None, *, allow_none_marker: bool = True) -> str:
    """规范化地区码：""(未知) | "NONE"(无付款资料) | 两位 ISO 大写国家码(如 "US")。"""
    code = (value or "").strip().upper()
    if not code:
        return ""
    if code == REGION_NONE:
        if allow_none_marker:
            return REGION_NONE
        raise ValueError("不支持手动标记为无付款资料")
    if not _ISO2_RE.fullmatch(code) or code == "ZZ":
        raise ValueError(f"无效的国家/地区代码: {value}")
    return code


def build_browser_proxy_url(profile: BrowserProfile | None) -> str | None:
    """若账号浏览器配置了代理，构造 httpx 可用的代理 URL。"""
    if profile is None:
        return None
    ptype = (profile.proxy_type or "").strip().lower()
    host = (profile.proxy_host or "").strip()
    port = profile.proxy_port
    if not ptype or not host or not port:
        return None
    if ptype not in ("http", "https", "socks5"):
        return None
    auth = ""
    if profile.proxy_username:
        user = quote(profile.proxy_username, safe="")
        pwd = quote(profile.proxy_password or "", safe="")
        auth = f"{user}:{pwd}@"
    return f"{ptype}://{auth}{host}:{port}"


def save_account_region(
    db: Session,
    account_id: int,
    *,
    region_code: str,
    region_source: str,
    region_profile_id: str = "",
    verified_at: datetime | None = None,
    commit: bool = True,
) -> Account | None:
    """写入或清除单个账号的地区状态。"""
    account = db.get(Account, account_id)
    if account is None:
        return None

    norm_code = normalize_region_code(region_code, allow_none_marker=True)
    norm_source = (region_source or "").strip().lower()
    if norm_source not in VALID_REGION_SOURCES:
        raise ValueError(f"不支持的地区来源: {region_source}")

    now = datetime.now(UTC)
    if not norm_code:
        account.region_code = ""
        account.region_source = ""
        account.region_profile_id = ""
        account.region_verified_at = None
    else:
        account.region_code = norm_code
        account.region_source = norm_source or REGION_SOURCE_MANUAL
        account.region_profile_id = (
            format_payments_profile_id(region_profile_id)
            if norm_source == REGION_SOURCE_VERIFIED and region_profile_id
            else ""
        )
        account.region_verified_at = verified_at or now
    account.updated_at = now
    if commit:
        db.commit()
        db.refresh(account)
    return account


def record_account_region(
    account_id: int,
    *,
    region_code: str,
    region_source: str,
    region_profile_id: str = "",
    verified_at: datetime | None = None,
) -> None:
    """供自动化线程/后台调用的独立会话写回方法。"""
    with get_db_session() as db:
        save_account_region(
            db,
            account_id,
            region_code=region_code,
            region_source=region_source,
            region_profile_id=region_profile_id,
            verified_at=verified_at,
            commit=True,
        )


def batch_set_manual_region(
    db: Session,
    account_ids: list[int],
    region_code: str,
) -> int:
    """批量手动标记账号地区（传空串表示清除地区标记）。"""
    norm_code = normalize_region_code(region_code, allow_none_marker=False)
    unique_ids = list(dict.fromkeys(account_ids))
    if not unique_ids:
        return 0
    accounts = db.query(Account).filter(Account.id.in_(unique_ids)).all()
    now = datetime.now(UTC)
    for acct in accounts:
        if not norm_code:
            acct.region_code = ""
            acct.region_source = ""
            acct.region_profile_id = ""
            acct.region_verified_at = None
        else:
            acct.region_code = norm_code
            acct.region_source = REGION_SOURCE_MANUAL
            acct.region_profile_id = ""
            acct.region_verified_at = now
        acct.updated_at = now
    db.commit()
    return len(accounts)


def _parse_cookies_json(raw: str | None) -> dict[str, str]:
    if not raw or not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return {str(k): str(v) for k, v in parsed.items() if v is not None}
    except Exception:
        pass
    return {}


def _apply_probe_result(
    db: Session,
    account_id: int,
    email: str,
    probe: PaymentsRegionProbeResult,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """将单次纯 HTTP 探测结果落库并返回统一摘要字典。"""
    now = datetime.now(UTC)
    if probe.status == "detected" and probe.country_code:
        save_account_region(
            db,
            account_id,
            region_code=probe.country_code,
            region_source=REGION_SOURCE_VERIFIED,
            region_profile_id=probe.profile_id,
            verified_at=now,
            commit=commit,
        )
        return {
            "account_id": account_id,
            "email": email,
            "status": "detected",
            "region_code": probe.country_code,
            "region_source": REGION_SOURCE_VERIFIED,
            "region_profile_id": probe.profile_id,
            "country_name": probe.country_name,
            "message": probe.message,
        }

    if probe.status == "no_profile":
        save_account_region(
            db,
            account_id,
            region_code=REGION_NONE,
            region_source=REGION_SOURCE_VERIFIED,
            region_profile_id="",
            verified_at=now,
            commit=commit,
        )
        return {
            "account_id": account_id,
            "email": email,
            "status": "no_profile",
            "region_code": REGION_NONE,
            "region_source": REGION_SOURCE_VERIFIED,
            "region_profile_id": "",
            "country_name": "",
            "message": probe.message,
        }

    return {
        "account_id": account_id,
        "email": email,
        "status": probe.status,
        "region_code": "",
        "region_source": "",
        "region_profile_id": "",
        "country_name": "",
        "message": probe.message,
    }


def probe_account_region(
    account_id: int,
    *,
    cookies_override: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """使用账号已保存的 Cookies 纯 HTTP 实测 Google Payments 地区。"""
    with get_db_session() as db:
        account = db.get(Account, account_id)
        if account is None:
            return {
                "account_id": account_id,
                "email": "",
                "status": "not_found",
                "region_code": "",
                "region_source": "",
                "region_profile_id": "",
                "country_name": "",
                "message": "账号不存在",
            }
        email = account.email
        cookies = (
            dict(cookies_override)
            if cookies_override is not None
            else _parse_cookies_json(account.cookies_json)
        )
        bp = (
            db.query(BrowserProfile)
            .filter(BrowserProfile.account_id == account_id)
            .order_by(BrowserProfile.id.asc())
            .first()
        )
        proxy_url = build_browser_proxy_url(bp)
        user_agent = (bp.user_agent or "").strip() if bp else ""

    if not cookies:
        return {
            "account_id": account_id,
            "email": email,
            "status": "no_cookies",
            "region_code": "",
            "region_source": "",
            "region_profile_id": "",
            "country_name": "",
            "message": "未保存 Cookies，请先登录账号",
        }

    probe = fetch_payments_region_by_cookies(
        cookies,
        proxy=proxy_url,
        user_agent=user_agent,
    )
    with get_db_session() as db:
        return _apply_probe_result(db, account_id, email, probe, commit=True)


def probe_region_after_cookies_saved(
    account_id: int,
    cookies: Mapping[str, str] | None = None,
    *,
    force: bool = False,
) -> dict[str, Any] | None:
    """登录成功或发现家庭组后顺手探测地区；失败静默不影响主流程。"""
    try:
        if not force:
            with get_db_session() as db:
                account = db.get(Account, account_id)
                if account is None:
                    return None
                # 已经有实测地区且不是无资料时，跳过重复请求；手动标记或未知则做实测确认
                if (
                    account.region_source == REGION_SOURCE_VERIFIED
                    and account.region_code
                    and account.region_code != REGION_NONE
                ):
                    return None
        res = probe_account_region(account_id, cookies_override=cookies)
        if res.get("status") in ("detected", "no_profile"):
            logger.info(
                "[region] account #%s 纯 HTTP 自动识别地区 → %s (%s)",
                account_id,
                res.get("region_code"),
                res.get("region_profile_id") or "no-pid",
            )
        else:
            logger.debug(
                "[region] account #%s 自动识别未命中: %s (%s)",
                account_id,
                res.get("status"),
                res.get("message"),
            )
        return res
    except Exception as exc:
        logger.warning("[region] account #%s 自动识别异常: %s", account_id, exc)
        return None


def batch_probe_regions(
    account_ids: list[int] | None = None,
    *,
    only_unknown: bool = False,
    max_concurrency: int = 3,
) -> dict[str, Any]:
    """批量纯 HTTP 探测多个账号的 Google Payments 地区（温和并发限流）。"""
    targets: list[tuple[int, str, dict[str, str], str | None, str]] = []
    with get_db_session() as db:
        if account_ids:
            unique_ids = list(dict.fromkeys(account_ids))
            accts_map = {
                a.id: a
                for a in db.query(Account).filter(Account.id.in_(unique_ids)).all()
            }
            ordered_accounts = [accts_map[aid] for aid in unique_ids if aid in accts_map]
        else:
            query = db.query(Account).filter(
                (Account.status.is_(None)) | (Account.status == ""),
                Account.cookies_json.isnot(None),
                Account.cookies_json != "",
            )
            if only_unknown:
                query = query.filter(
                    (Account.region_code.is_(None)) | (Account.region_code == "")
                )
            ordered_accounts = query.order_by(Account.id.asc()).all()

        if ordered_accounts:
            target_ids = [a.id for a in ordered_accounts]
            bp_map: dict[int, BrowserProfile] = {}
            for bp in (
                db.query(BrowserProfile)
                .filter(BrowserProfile.account_id.in_(target_ids))
                .order_by(BrowserProfile.id.asc())
                .all()
            ):
                if bp.account_id is not None and bp.account_id not in bp_map:
                    bp_map[bp.account_id] = bp
            for acct in ordered_accounts:
                bp = bp_map.get(acct.id)
                targets.append(
                    (
                        acct.id,
                        acct.email,
                        _parse_cookies_json(acct.cookies_json),
                        build_browser_proxy_url(bp),
                        (bp.user_agent or "").strip() if bp else "",
                    )
                )

    if not targets:
        return {
            "total": 0,
            "us_count": 0,
            "other_count": 0,
            "no_profile_count": 0,
            "no_cookies_count": 0,
            "auth_expired_count": 0,
            "error_count": 0,
            "message": "没有需要检测地区的账号（请确认账号已保存 Cookies）",
            "results": [],
        }

    # 仅网络探测在线程池并发执行，数据库读写全部集中在主线程完成
    order_map = {item[0]: idx for idx, item in enumerate(targets)}
    network_probes: dict[int, tuple[str, PaymentsRegionProbeResult]] = {}
    results: list[dict[str, Any]] = []
    to_fetch: list[tuple[int, str, dict[str, str], str | None, str]] = []
    for item in targets:
        aid, email, cookies, _proxy, _ua = item
        if not cookies:
            results.append(
                {
                    "account_id": aid,
                    "email": email,
                    "status": "no_cookies",
                    "region_code": "",
                    "region_source": "",
                    "region_profile_id": "",
                    "country_name": "",
                    "message": "未保存 Cookies，请先登录账号",
                }
            )
        else:
            to_fetch.append(item)

    if to_fetch:
        workers = max(1, min(max_concurrency, len(to_fetch)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="region-probe") as pool:
            future_map = {
                pool.submit(
                    fetch_payments_region_by_cookies,
                    cookies,
                    proxy=proxy_url,
                    user_agent=user_agent,
                ): (aid, email)
                for aid, email, cookies, proxy_url, user_agent in to_fetch
            }
            for future in as_completed(future_map):
                aid, email = future_map[future]
                try:
                    network_probes[aid] = (email, future.result())
                except Exception as exc:
                    logger.warning("[region] batch probe account #%s 异常: %s", aid, exc)
                    results.append(
                        {
                            "account_id": aid,
                            "email": email,
                            "status": "error",
                            "region_code": "",
                            "region_source": "",
                            "region_profile_id": "",
                            "country_name": "",
                            "message": f"检测异常: {exc}",
                        }
                    )

    if network_probes:
        with get_db_session() as db:
            for aid in sorted(network_probes, key=lambda x: order_map.get(x, 0)):
                email, probe = network_probes[aid]
                results.append(_apply_probe_result(db, aid, email, probe, commit=False))
            db.commit()

    results.sort(key=lambda item: order_map.get(item["account_id"], 0))

    us_count = sum(1 for r in results if r["status"] == "detected" and r["region_code"] == "US")
    other_count = sum(
        1 for r in results if r["status"] == "detected" and r["region_code"] not in ("", "US")
    )
    no_profile_count = sum(1 for r in results if r["status"] == "no_profile")
    no_cookies_count = sum(1 for r in results if r["status"] == "no_cookies")
    auth_expired_count = sum(1 for r in results if r["status"] == "auth_expired")
    error_count = sum(1 for r in results if r["status"] not in ("detected", "no_profile", "no_cookies", "auth_expired"))

    parts: list[str] = []
    if us_count:
        parts.append(f"美区 {us_count}")
    if other_count:
        parts.append(f"非美区 {other_count}")
    if no_profile_count:
        parts.append(f"无付款资料 {no_profile_count}")
    if auth_expired_count:
        parts.append(f"Cookies 失效 {auth_expired_count}")
    if no_cookies_count:
        parts.append(f"未登录 {no_cookies_count}")
    if error_count:
        parts.append(f"失败 {error_count}")
    summary = "、".join(parts) if parts else "无变化"

    return {
        "total": len(results),
        "us_count": us_count,
        "other_count": other_count,
        "no_profile_count": no_profile_count,
        "no_cookies_count": no_cookies_count,
        "auth_expired_count": auth_expired_count,
        "error_count": error_count,
        "message": f"地区检测完成（共 {len(results)} 个）：{summary}",
        "results": results,
    }
