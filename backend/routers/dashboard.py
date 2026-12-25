"""仪表盘路由 - 统计概览"""
from __future__ import annotations

import re
import time
from datetime import UTC, date, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from core.constants import FAMILY_MAX_MEMBERS
from deps import verify_token
from models.database import get_db
from models.orm import Account, BrowserProfile, Group, PaymentProfile, SmsProvider
from services.automation.job_manager import automation_job_manager
from services.browser import browser_manager
from services.region import REGION_NONE

router = APIRouter(prefix="/dashboard", tags=["仪表盘"], dependencies=[Depends(verify_token)])

_EXPIRY_WARNING_DAYS = 14
_CN_DATE_RE = re.compile(r"(\d{4})\s*年\s*(\d{1,2})\s*月\s*(\d{1,2})\s*日")
_ISO_DATE_RE = re.compile(r"(\d{4})[-/](\d{1,2})[-/](\d{1,2})")
_EN_DATE_FORMATS = (
    "%b %d, %Y",
    "%B %d, %Y",
    "%d %b %Y",
    "%d %B %Y",
)


def _parse_subscription_expiry(raw: str | None) -> date | None:
    """解析订阅到期日（兼容中文 `2027年1月13日`、ISO 及英文 `Mar 23, 2026`）。"""
    text = (raw or "").strip()
    if not text:
        return None
    cn_match = _CN_DATE_RE.search(text)
    if cn_match:
        try:
            return date(int(cn_match.group(1)), int(cn_match.group(2)), int(cn_match.group(3)))
        except ValueError:
            return None
    iso_match = _ISO_DATE_RE.search(text)
    if iso_match:
        try:
            return date(int(iso_match.group(1)), int(iso_match.group(2)), int(iso_match.group(3)))
        except ValueError:
            return None
    for fmt in _EN_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _format_dt(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.isoformat()


def _ts_to_iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(float(ts), tz=UTC).isoformat()
    except (TypeError, ValueError, OSError):
        return None


def _collect_runtime_summary(
    db: Session,
    accounts_by_id: dict[int, Account],
) -> dict[str, Any]:
    """采集当前运行的浏览器实例与近期后台自动化任务。"""
    try:
        running_profile_ids = list(browser_manager.get_running_ids())
    except Exception:
        running_profile_ids = []

    running_browser_accounts: list[dict[str, Any]] = []
    if running_profile_ids:
        profiles = (
            db.query(BrowserProfile)
            .filter(BrowserProfile.id.in_(running_profile_ids))
            .all()
        )
        profiles_by_id = {p.id: p for p in profiles}
        for pid in running_profile_ids:
            profile = profiles_by_id.get(pid)
            acct = accounts_by_id.get(profile.account_id) if (profile and profile.account_id) else None
            running_browser_accounts.append(
                {
                    "profile_id": pid,
                    "account_id": profile.account_id if profile else None,
                    "email": acct.email if acct else (profile.name if profile else f"Profile #{pid}"),
                }
            )

    try:
        raw_jobs = automation_job_manager.list_jobs()
    except Exception:
        raw_jobs = []

    now_ts = time.time()
    sorted_jobs = sorted(
        raw_jobs,
        key=lambda j: float(j.get("started_at") or 0.0),
        reverse=True,
    )
    running_jobs = sum(1 for j in sorted_jobs if j.get("status") == "running")

    recent_jobs: list[dict[str, Any]] = []
    for job in sorted_jobs[:8]:
        account_id = job.get("account_id")
        acct = accounts_by_id.get(account_id) if isinstance(account_id, int) else None
        steps = job.get("steps") or []
        last_step = steps[-1] if steps else {}
        result = job.get("result") or {}
        started_at = float(job.get("started_at") or 0.0)
        finished_at = job.get("finished_at")
        end_ts = float(finished_at) if finished_at is not None else now_ts
        duration_ms = max(0, int((end_ts - started_at) * 1000)) if started_at > 0 else 0

        message = str(result.get("message") or last_step.get("message") or last_step.get("name") or "")
        recent_jobs.append(
            {
                "job_id": str(job.get("job_id") or ""),
                "account_id": account_id,
                "account_email": acct.email if acct else "",
                "action": str(job.get("action") or ""),
                "op_key": str(job.get("op_key") or job.get("action") or ""),
                "status": str(job.get("status") or "running"),
                "started_at": _ts_to_iso(started_at) if started_at > 0 else None,
                "finished_at": _ts_to_iso(finished_at) if finished_at is not None else None,
                "duration_ms": duration_ms,
                "step_count": len(steps),
                "current_step": str(last_step.get("name") or ""),
                "message": message,
            }
        )

    return {
        "running_browsers": len(running_profile_ids),
        "running_browser_accounts": running_browser_accounts,
        "running_jobs": running_jobs,
        "recent_jobs": recent_jobs,
    }


def _collect_resources_summary(
    db: Session,
    accounts_by_id: dict[int, Account],
) -> dict[str, Any]:
    """采集浏览器并发池配额、各实例状态/RSS、排队任务数与容器真实内存水位。"""
    try:
        pool = browser_manager.get_pool_summary()
    except Exception:
        pool = {
            "running_count": 0,
            "launching_count": 0,
            "max_concurrent": 0,
            "busy_count": 0,
            "waiting_manual_count": 0,
            "idle_count": 0,
            "instances": [],
            "memory": {
                "available": False,
                "source": "unavailable",
                "used_mb": 0.0,
                "raw_used_mb": 0.0,
                "limit_mb": 0.0,
                "available_mb": 0.0,
                "usage_percent": 0.0,
                "pressure_level": "normal",
            },
        }

    instances = list(pool.get("instances") or [])
    profile_ids = [item["profile_id"] for item in instances if item.get("profile_id") is not None]
    profiles_by_id: dict[int, BrowserProfile] = {}
    if profile_ids:
        profiles = db.query(BrowserProfile).filter(BrowserProfile.id.in_(profile_ids)).all()
        profiles_by_id = {p.id: p for p in profiles}

    enriched_instances: list[dict[str, Any]] = []
    for item in instances:
        pid = item.get("profile_id")
        profile = profiles_by_id.get(pid) if pid is not None else None
        acct_id = item.get("account_id") or (profile.account_id if profile else None)
        acct = accounts_by_id.get(acct_id) if acct_id is not None else None
        enriched_instances.append(
            {
                "profile_id": pid,
                "account_id": acct_id,
                "email": acct.email if acct else (profile.name if profile else f"Profile #{pid}"),
                "state": item.get("state", "idle"),
                "rss_mb": item.get("rss_mb", 0.0),
                "idle_seconds": item.get("idle_seconds", 0),
                "task_count": item.get("task_count", 0),
                "manual_reason": item.get("manual_reason", ""),
            }
        )

    try:
        raw_jobs = automation_job_manager.list_jobs()
    except Exception:
        raw_jobs = []
    queued_jobs = sum(1 for j in raw_jobs if j.get("status") == "queued")

    return {
        "max_concurrent_browsers": int(pool.get("max_concurrent") or 0),
        "running_browsers": int(pool.get("running_count") or 0),
        "launching_browsers": int(pool.get("launching_count") or 0),
        "busy_browsers": int(pool.get("busy_count") or 0),
        "waiting_manual_browsers": int(pool.get("waiting_manual_count") or 0),
        "idle_browsers": int(pool.get("idle_count") or 0),
        "queued_jobs": queued_jobs,
        "browser_instances": enriched_instances,
        "memory": pool.get("memory") or {},
    }


def _effective_region(
    acct: Account,
    pp: PaymentProfile | None,
) -> tuple[str, str, str]:
    """解析账号当前权威地区：(region_code, region_source, region_profile_id)。"""
    code = (acct.region_code or "").strip().upper()
    source = (acct.region_source or "").strip().lower()
    pid = (acct.region_profile_id or "").strip()
    if code:
        return code, source, pid
    if pp is not None and pp.status == "verified" and (pp.country or "").strip():
        return (pp.country or "").strip().upper(), "verified", (pp.payments_profile_id or "").strip()
    return "", "", ""


def _build_alerts(
    accounts: list[Account],
    payments_by_account: dict[int, PaymentProfile],
    today: date,
) -> list[dict[str, Any]]:
    """按严重程度生成仪表盘待处理异常与提醒列表。"""
    alerts: list[dict[str, Any]] = []

    # 1. 改美区失败（若后续已实测或手动确认为 US 则不再报失败）
    failed_payments: list[tuple[Account, PaymentProfile]] = []
    for acct in accounts:
        pp = payments_by_account.get(acct.id)
        code, _, _ = _effective_region(acct, pp)
        if pp is not None and pp.status == "failed" and code != "US":
            failed_payments.append((acct, pp))
    if failed_payments:
        alerts.append(
            {
                "key": "payments_failed",
                "severity": "error",
                "title": "改美区失败",
                "count": len(failed_payments),
                "description": f"{len(failed_payments)} 个账号最近一次改美区未通过，需排查重试",
                "route": "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": pp.provider_error_code or "切换失败",
                        "group_id": acct.family_group_id,
                    }
                    for acct, pp in failed_payments[:3]
                ],
            }
        )

    # 2. 标记为不可用的账号
    unusable = [a for a in accounts if (a.status or "") == "unusable"]
    if unusable:
        alerts.append(
            {
                "key": "unusable_accounts",
                "severity": "error",
                "title": "不可用账号",
                "count": len(unusable),
                "description": f"{len(unusable)} 个账号当前处于不可用状态",
                "route": "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": "不可用",
                        "group_id": acct.family_group_id,
                    }
                    for acct in unusable[:3]
                ],
            }
        )

    abandoned = [a for a in accounts if (a.status or "") == "abandoned"]
    if abandoned:
        alerts.append(
            {
                "key": "abandoned_accounts",
                "severity": "warning",
                "title": "废弃号账号",
                "count": len(abandoned),
                "description": f"{len(abandoned)} 个账号已被 Google 判定为废弃号并自动停止任务",
                "route": "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": "废弃号",
                        "group_id": acct.family_group_id,
                    }
                    for acct in abandoned[:3]
                ],
            }
        )

    active_accounts = [a for a in accounts if (a.status or "") == ""]

    # 3. 订阅即将到期或已过期（14 天内）
    expiring_cutoff = today + timedelta(days=_EXPIRY_WARNING_DAYS)
    expiring: list[tuple[Account, int]] = []
    for acct in active_accounts:
        expiry_date = _parse_subscription_expiry(acct.subscription_expiry)
        if expiry_date is not None and expiry_date <= expiring_cutoff:
            expiring.append((acct, (expiry_date - today).days))
    expiring.sort(key=lambda item: item[1])
    if expiring:
        alerts.append(
            {
                "key": "subscription_expiring",
                "severity": "warning",
                "title": "订阅即将到期",
                "count": len(expiring),
                "description": f"{len(expiring)} 个账号订阅已过期或在 {_EXPIRY_WARNING_DAYS} 天内到期",
                "route": "/groups",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": (
                            f"已过期 {abs(days)} 天"
                            if days < 0
                            else ("今日到期" if days == 0 else f"{days} 天后到期")
                        ),
                        "group_id": acct.family_group_id,
                    }
                    for acct, days in expiring[:3]
                ],
            }
        )

    # 4. 待接受家庭组邀请
    pending = [a for a in accounts if bool(a.is_family_pending)]
    if pending:
        group_ids = {a.family_group_id for a in pending if a.family_group_id}
        route = f"/groups/{next(iter(group_ids))}" if len(group_ids) == 1 else "/groups"
        alerts.append(
            {
                "key": "pending_invites",
                "severity": "warning",
                "title": "待接受家庭组邀请",
                "count": len(pending),
                "description": f"{len(pending)} 个成员账号已发出邀请但尚未接受",
                "route": route,
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": "待接受",
                        "group_id": acct.family_group_id,
                    }
                    for acct in pending[:3]
                ],
            }
        )

    # 5. 缺少登录态 Cookies
    missing_cookies = [a for a in active_accounts if not (a.cookies_json or "").strip()]
    if missing_cookies:
        alerts.append(
            {
                "key": "missing_cookies",
                "severity": "warning",
                "title": "缺少登录凭证",
                "count": len(missing_cookies),
                "description": f"{len(missing_cookies)} 个正常账号尚未保存 Cookies，无法直接协议操作",
                "route": "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": "未登录",
                        "group_id": acct.family_group_id,
                    }
                    for acct in missing_cookies[:3]
                ],
            }
        )

    # 6. 明确需要改美区（已实测非美区 / 无付款资料 / 已配置待切换，排除失败项）
    need_change_items: list[tuple[Account, str]] = []
    unknown_region_items: list[Account] = []
    for acct in active_accounts:
        pp = payments_by_account.get(acct.id)
        code, _, _ = _effective_region(acct, pp)
        if code == "US":
            continue
        if pp is not None and pp.status == "failed":
            continue
        if code == REGION_NONE:
            need_change_items.append((acct, "无付款资料"))
        elif code:
            need_change_items.append((acct, f"地区 {code}"))
        elif pp is not None and pp.status == "configured":
            need_change_items.append((acct, "已配置待切换"))
        else:
            unknown_region_items.append(acct)

    if need_change_items:
        has_detected_non_us = any(
            _effective_region(acct, payments_by_account.get(acct.id))[0] not in ("", "US")
            for acct, _ in need_change_items
        )
        alerts.append(
            {
                "key": "region_need_change",
                "severity": "warning",
                "title": "待改美区",
                "count": len(need_change_items),
                "description": f"{len(need_change_items)} 个正常账号非美区或待执行切换，需改美区后拉组",
                "route": "/accounts?region=need_change" if has_detected_non_us else "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": detail,
                        "group_id": acct.family_group_id,
                    }
                    for acct, detail in need_change_items[:3]
                ],
            }
        )

    # 7. 尚未检测地区（低优先级，引导去账号页一键批量纯 HTTP 检测或手动标记）
    if unknown_region_items:
        alerts.append(
            {
                "key": "region_unknown",
                "severity": "info",
                "title": "待检测地区",
                "count": len(unknown_region_items),
                "description": f"{len(unknown_region_items)} 个正常账号地区未知，可前往账号页一键批量检测",
                "route": "/accounts?region=unknown",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": (
                            "有 CK 可检测"
                            if (acct.cookies_json or "").strip()
                            else "未登录"
                        ),
                        "group_id": acct.family_group_id,
                    }
                    for acct in unknown_region_items[:3]
                ],
            }
        )

    # 8. 缺少 2FA 密钥
    missing_2fa = [a for a in active_accounts if not (a.totp_secret or "").strip()]
    if missing_2fa:
        alerts.append(
            {
                "key": "missing_2fa",
                "severity": "info",
                "title": "未配置 2FA",
                "count": len(missing_2fa),
                "description": f"{len(missing_2fa)} 个正常账号未录入 TOTP 密钥，重验证可能受阻",
                "route": "/accounts",
                "samples": [
                    {
                        "id": acct.id,
                        "email": acct.email,
                        "detail": "无 2FA",
                        "group_id": acct.family_group_id,
                    }
                    for acct in missing_2fa[:3]
                ],
            }
        )

    return alerts


@router.get("")
async def get_stats(db: Session = Depends(get_db)):
    """获取仪表盘统计数据"""
    accounts = db.query(Account).all()
    groups = db.query(Group).all()
    payment_profiles = db.query(PaymentProfile).all()
    sms_providers = db.query(SmsProvider).order_by(SmsProvider.id.asc()).all()

    accounts_by_id = {a.id: a for a in accounts}
    payments_by_account = {p.account_id: p for p in payment_profiles}
    groups_by_id = {g.id: g for g in groups}

    total_accounts = len(accounts)
    total_groups = len(groups)

    with_2fa = sum(1 for a in accounts if bool((a.totp_secret or "").strip()))
    without_2fa = total_accounts - with_2fa
    with_group = sum(1 for a in accounts if a.family_group_id is not None)
    with_cookies = sum(1 for a in accounts if bool((a.cookies_json or "").strip()))
    active_count = sum(1 for a in accounts if (a.status or "") == "")
    retired_count = sum(1 for a in accounts if (a.status or "") == "retired")
    unusable_count = sum(1 for a in accounts if (a.status or "") == "unusable")
    abandoned_count = sum(1 for a in accounts if (a.status or "") == "abandoned")
    ungrouped_active = sum(
        1 for a in accounts if a.family_group_id is None and (a.status or "") == ""
    )
    pending_invites = sum(1 for a in accounts if bool(a.is_family_pending))

    sub_ultra = sum(1 for a in accounts if (a.subscription_status or "").casefold() == "ultra")
    sub_free = sum(1 for a in accounts if (a.subscription_status or "").casefold() == "free")
    sub_unknown = total_accounts - sub_ultra - sub_free

    # 地区 & 付款资料汇总（统一计入原生美区实测 + 手动标记 + 改区验证）
    verified_us = 0
    verified_us_manual = 0
    verified_other = 0
    payments_failed = 0
    payments_configured = 0
    region_no_profile = 0
    region_unknown = 0
    for acct in accounts:
        pp = payments_by_account.get(acct.id)
        code, source, _ = _effective_region(acct, pp)
        if code == "US":
            verified_us += 1
            if source == "manual":
                verified_us_manual += 1
        elif pp is not None and pp.status == "failed":
            payments_failed += 1
        elif code not in ("", REGION_NONE):
            verified_other += 1
        elif pp is not None and pp.status == "configured":
            payments_configured += 1
        elif code == REGION_NONE:
            region_no_profile += 1
        else:
            region_unknown += 1
    payments_unconfigured = region_unknown + region_no_profile

    # 家庭组席位汇总
    members_by_group: dict[int, list[Account]] = {}
    for acct in accounts:
        if acct.family_group_id is not None:
            members_by_group.setdefault(acct.family_group_id, []).append(acct)

    group_items: list[dict[str, Any]] = []
    total_seats_used = 0
    total_available_seats = 0
    full_groups = 0

    for group in groups:
        local_members = members_by_group.get(group.id, [])
        group_pending = sum(1 for a in local_members if bool(a.is_family_pending))
        joined_local = sum(1 for a in local_members if not bool(a.is_family_pending))
        effective_members = max(int(group.member_count or 0), joined_local)
        occupied = min(FAMILY_MAX_MEMBERS, effective_members + group_pending)
        available = max(0, FAMILY_MAX_MEMBERS - effective_members - group_pending)

        total_seats_used += occupied
        total_available_seats += available
        if available == 0:
            full_groups += 1

        main_acct = accounts_by_id.get(group.main_account_id) if group.main_account_id else None
        sub_source = main_acct
        if not sub_source or not (sub_source.subscription_status or sub_source.subscription_expiry):
            sub_source = next(
                (a for a in local_members if a.subscription_status or a.subscription_expiry),
                main_acct,
            )

        group_items.append(
            {
                "id": group.id,
                "name": group.name,
                "main_account_id": group.main_account_id,
                "main_account_email": main_acct.email if main_acct else "",
                "member_count": effective_members,
                "local_account_count": len(local_members),
                "pending_count": group_pending,
                "max_seats": FAMILY_MAX_MEMBERS,
                "available_seats": available,
                "subscription_status": (sub_source.subscription_status or "") if sub_source else "",
                "subscription_expiry": (sub_source.subscription_expiry or "") if sub_source else "",
                "updated_at": _format_dt(group.updated_at),
            }
        )

    group_items.sort(
        key=lambda g: (
            g["pending_count"] == 0,
            g["available_seats"] == 0,
            -(
                datetime.fromisoformat(g["updated_at"]).timestamp()
                if g["updated_at"]
                else 0.0
            ),
            g["id"],
        )
    )

    # 最近更新的账号
    sorted_recent = sorted(
        accounts,
        key=lambda a: (
            (
                a.updated_at.replace(tzinfo=UTC)
                if (a.updated_at and a.updated_at.tzinfo is None)
                else a.updated_at
            )
            or datetime.min.replace(tzinfo=UTC),
            a.id,
        ),
        reverse=True,
    )[:8]
    recent_accounts = []
    for acct in sorted_recent:
        pp = payments_by_account.get(acct.id)
        grp = groups_by_id.get(acct.family_group_id) if acct.family_group_id else None
        eff_code, eff_source, eff_pid = _effective_region(acct, pp)
        recent_accounts.append(
            {
                "id": acct.id,
                "email": acct.email,
                "status": acct.status or "",
                "group_id": acct.family_group_id,
                "group_name": grp.name if grp else "",
                "is_family_pending": bool(acct.is_family_pending),
                "subscription_status": acct.subscription_status or "",
                "subscription_expiry": acct.subscription_expiry or "",
                "has_cookies": bool((acct.cookies_json or "").strip()),
                "has_2fa": bool((acct.totp_secret or "").strip()),
                "region_code": eff_code,
                "region_source": eff_source,
                "region_profile_id": eff_pid,
                "payment_country": (pp.country or "").upper() if pp else "",
                "payment_status": pp.status if pp else "",
                "updated_at": _format_dt(acct.updated_at),
            }
        )

    today = datetime.now(UTC).date()
    alerts = _build_alerts(accounts, payments_by_account, today)
    runtime_summary = _collect_runtime_summary(db, accounts_by_id)
    resources_summary = _collect_resources_summary(db, accounts_by_id)

    sms_items = [
        {
            "id": p.id,
            "name": p.name,
            "provider_type": p.provider_type,
            "balance": p.balance or "",
        }
        for p in sms_providers
    ]

    return {
        "total_accounts": total_accounts,
        "total_groups": total_groups,
        "with_2fa": with_2fa,
        "without_2fa": without_2fa,
        "with_group": with_group,
        "recent_accounts": recent_accounts,
        "accounts_summary": {
            "total": total_accounts,
            "active": active_count,
            "retired": retired_count,
            "unusable": unusable_count,
            "abandoned": abandoned_count,
            "with_cookies": with_cookies,
            "without_cookies": total_accounts - with_cookies,
            "with_2fa": with_2fa,
            "without_2fa": without_2fa,
            "with_group": with_group,
            "ungrouped": ungrouped_active,
            "pending_invites": pending_invites,
            "subscriptions": {
                "ultra": sub_ultra,
                "free": sub_free,
                "unknown": sub_unknown,
            },
        },
        "payments_summary": {
            "verified_us": verified_us,
            "verified_us_manual": verified_us_manual,
            "verified_other": verified_other,
            "failed": payments_failed,
            "configured": payments_configured,
            "no_profile": region_no_profile,
            "unknown": region_unknown,
            "unconfigured": payments_unconfigured,
        },
        "groups_summary": {
            "total_groups": total_groups,
            "total_seats_used": total_seats_used,
            "total_seats_capacity": total_groups * FAMILY_MAX_MEMBERS,
            "available_seats": total_available_seats,
            "full_groups": full_groups,
            "pending_invites": pending_invites,
            "items": group_items[:8],
        },
        "runtime_summary": runtime_summary,
        "resources_summary": resources_summary,
        "alerts": alerts,
        "sms_summary": {
            "provider_count": len(sms_items),
            "providers": sms_items,
        },
    }
