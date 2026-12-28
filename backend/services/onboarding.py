"""新手引导与新设备环境自检服务。

通过实时统计数据库真实状态（账号数、Cookies、地区确认、家庭组）以及执行轻量
环境/Google 连通性自检，驱动零基础小白的上手清单，不再依赖易丢失的本地缓存。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
from sqlalchemy import func, text
from sqlalchemy.orm import Session

import config
from models.orm import Account, Group, SmsProvider
from services import runtime_config

GOOGLE_PROBES: tuple[tuple[str, str, str], ...] = (
    ("google_accounts", "Google 登录服务", "https://accounts.google.com/generate_204"),
    ("google_payments", "Google 付款中心", "https://payments.google.com"),
)

_CHROMIUM_CANDIDATES: tuple[str, ...] = (
    "/usr/bin/chromium",
    "/usr/bin/chromium-browser",
    "/usr/bin/google-chrome",
    "/usr/bin/google-chrome-stable",
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
)


def find_chromium_binary() -> str | None:
    """查找当前运行环境中可用的 Chromium / Chrome 可执行文件路径。"""
    for variable in ("ACCOPS_CHROMIUM_BINARY", "CHROME_PATH", "BROWSER_PATH"):
        env_path = (os.environ.get(variable) or "").strip()
        if env_path and Path(env_path).is_file():
            return env_path

    for candidate in _CHROMIUM_CANDIDATES:
        if Path(candidate).is_file():
            return candidate

    for cmd in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        found = shutil.which(cmd)
        if found:
            return found
    return None


def get_onboarding_state(db: Session) -> dict[str, Any]:
    """汇总新设备零基础引导进度（基于数据库真实状态自动判定）。"""
    accounts_total = db.query(func.count(Account.id)).scalar() or 0
    cookies_ready_count = (
        db.query(func.count(Account.id))
        .filter(Account.cookies_json.isnot(None), func.trim(Account.cookies_json) != "")
        .scalar()
        or 0
    )
    region_confirmed_count = (
        db.query(func.count(Account.id))
        .filter(Account.region_code.isnot(None), func.trim(Account.region_code) != "")
        .scalar()
        or 0
    )
    groups_total = db.query(func.count(Group.id)).scalar() or 0
    sms_providers_count = db.query(func.count(SmsProvider.id)).scalar() or 0

    dismissed = runtime_config.get_bool("onboarding_dismissed")
    env_verified_at = runtime_config.get_str("onboarding_env_verified_at").strip()
    has_payment_card = bool(runtime_config.get_str("card_number").strip())
    has_cliproxy = bool(
        runtime_config.get_str("cliproxy_base_url").strip()
        and runtime_config.get_str("cliproxy_api_key").strip()
    )
    auto_clean_storage = runtime_config.get_bool("auto_clean_storage")
    is_docker = os.environ.get("ACCOPS_DOCKER") == "1"

    steps = [
        {
            "key": "env_check",
            "title": "检查运行环境与 Google 网络连通性",
            "description": "一键确认数据库、内置浏览器和 Google 访问都正常，避免后面登录时报网络超时。",
            "done": bool(env_verified_at),
            "action_label": "一键检测环境",
            "action_type": "self_check",
            "detail": f"最近通过于 {env_verified_at[:16].replace('T', ' ')} UTC" if env_verified_at else "换到新设备后建议先测一次",
        },
        {
            "key": "import_accounts",
            "title": "导入你的第一批 Google 账号",
            "description": "直接粘贴「邮箱----密码----辅助邮箱----2FA密钥」，系统会自动识别每一项。",
            "done": accounts_total > 0,
            "action_label": "去批量导入",
            "action_type": "navigate",
            "target_path": "/accounts?action=import",
            "detail": f"已导入 {accounts_total} 个账号" if accounts_total > 0 else "还没有账号，导入后就能开始自动操作",
        },
        {
            "key": "login_cookies",
            "title": "登录账号并保存登录状态 (Cookies)",
            "description": "在账号列表点行内蓝色登录图标自动登录；遇到验证码点右上角「远程桌面」手动点过去即可。",
            "done": cookies_ready_count > 0,
            "action_label": "去登录账号",
            "action_type": "navigate",
            "target_path": "/accounts",
            "detail": f"已有 {cookies_ready_count}/{accounts_total} 个账号保存了 Cookies"
            if accounts_total > 0
            else "导入账号后即可一键自动登录",
        },
        {
            "key": "check_region",
            "title": "检测并确认账号所属地区（建议美区 US）",
            "description": "点顶部「检测地区」免开浏览器秒测原生美区；非美区账号后续可在家庭组内一键改美区。",
            "done": region_confirmed_count > 0,
            "action_label": "去检测地区",
            "action_type": "navigate",
            "target_path": "/accounts?region=unknown",
            "detail": f"已确认 {region_confirmed_count}/{accounts_total} 个账号地区"
            if accounts_total > 0
            else "组家庭组前需确保主号和成员在同一个国家/地区",
        },
        {
            "key": "create_group",
            "title": "创建家庭组并拉入同地区成员",
            "description": "在「分组管理」选一个美区主号建组并邀请成员，回账号页切「按组」视图就能一眼看清谁管谁。",
            "done": groups_total > 0,
            "action_label": "去创建分组",
            "action_type": "navigate",
            "target_path": "/groups",
            "detail": f"已创建 {groups_total} 个家庭组" if groups_total > 0 else "最多支持 1 个管理员 + 5 个成员",
        },
    ]

    completed_count = sum(1 for step in steps if step["done"])
    total_steps = len(steps)
    all_completed = completed_count == total_steps

    optional_configs = [
        {
            "key": "payment_card",
            "title": "改区 / 年龄认证默认卡",
            "configured": has_payment_card,
            "hint": "需要把非美区账号切到美区、或触发年龄认证时才需要填",
            "target_path": "/settings",
        },
        {
            "key": "sms_provider",
            "title": "接码平台",
            "configured": sms_providers_count > 0,
            "hint": "仅当账号登录要求短信验证时才需要配置",
            "target_path": "/sms",
        },
        {
            "key": "auto_clean_storage",
            "title": "自动清理浏览器缓存",
            "configured": auto_clean_storage,
            "hint": "默认已开启，防止长时间运行撑爆磁盘",
            "target_path": "/settings",
        },
        {
            "key": "cliproxy",
            "title": "CLIProxyAPI 凭证同步",
            "configured": has_cliproxy,
            "hint": "需要把 OAuth 凭证一键上传到 CLIProxyAPI 时才需要填",
            "target_path": "/settings",
        },
    ]

    return {
        "dismissed": dismissed,
        "should_show_banner": (not dismissed) and (not all_completed),
        "all_completed": all_completed,
        "completed_count": completed_count,
        "total_steps": total_steps,
        "env_verified_at": env_verified_at or None,
        "docker": is_docker,
        "metrics": {
            "accounts_total": accounts_total,
            "cookies_ready_count": cookies_ready_count,
            "region_confirmed_count": region_confirmed_count,
            "groups_total": groups_total,
        },
        "steps": steps,
        "optional_configs": optional_configs,
    }


def set_onboarding_dismissed(dismissed: bool) -> None:
    """保存引导卡片的隐藏/显示偏好。"""
    runtime_config.set_value("onboarding_dismissed", "true" if dismissed else "false")


async def _probe_http_endpoint(
    key: str,
    label: str,
    url: str,
    *,
    timeout: float = 6.0,
) -> dict[str, Any]:
    started = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=timeout,
            follow_redirects=True,
            trust_env=True,
        ) as client:
            resp = await client.get(url)
        latency_ms = int((time.perf_counter() - started) * 1000)
        # Google 服务端返回 2xx/3xx/4xx（如重定向或未登录页）都代表网络连通正常
        ok = resp.status_code < 500
        return {
            "key": key,
            "label": label,
            "status": "ok" if ok else "warn",
            "latency_ms": latency_ms,
            "message": f"连通正常（HTTP {resp.status_code}，{latency_ms}ms）"
            if ok
            else f"服务端返回异常状态码 HTTP {resp.status_code}（{latency_ms}ms）",
            "suggestion": "" if ok else "请稍后重试，或检查当前网络节点是否受 Google 限制。",
        }
    except Exception as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        err_name = type(exc).__name__
        return {
            "key": key,
            "label": label,
            "status": "error",
            "latency_ms": latency_ms,
            "message": f"无法连接（{err_name}，耗时 {latency_ms}ms）",
            "suggestion": "请检查宿主机代理是否已开启全局/允许局域网连接，或在账号浏览器设置里配置代理。",
        }


async def run_environment_self_check(db: Session) -> dict[str, Any]:
    """执行一键环境与 Google 连通性自检。"""
    checks: list[dict[str, Any]] = []

    # 1. 数据库连通性
    db_start = time.perf_counter()
    try:
        db.execute(text("SELECT 1"))
        db_ms = int((time.perf_counter() - db_start) * 1000)
        checks.append({
            "key": "database",
            "label": "PostgreSQL 数据库",
            "status": "ok",
            "latency_ms": db_ms,
            "message": f"连接正常（{db_ms}ms）",
            "suggestion": "",
        })
    except Exception as exc:
        database_suggestion = (
            "请重启 AccOps 应用；如仍失败，请查看应用内环境状态或桌面应用日志。"
            if config.DESKTOP
            else "请前往「环境配置」检查数据库连接，或查看 docker compose logs postgres 后重新运行 ./start.sh。"
        )
        checks.append({
            "key": "database",
            "label": "PostgreSQL 数据库",
            "status": "error",
            "latency_ms": None,
            "message": f"数据库连接异常：{exc}",
            "suggestion": database_suggestion,
        })

    # 2. 内置 Chromium 浏览器
    browser_bin = find_chromium_binary()
    if browser_bin:
        checks.append({
            "key": "browser",
            "label": "内置 Chromium 浏览器",
            "status": "ok",
            "latency_ms": None,
            "message": f"已就绪（{browser_bin}）",
            "suggestion": "",
        })
    else:
        browser_suggestion = (
            "请重启 AccOps 应用；如仍失败，请查看应用内环境状态或桌面应用日志，必要时重新安装客户端。"
            if config.DESKTOP
            else "请使用 Docker 方式启动（./start.sh 会自动包含浏览器），或在本机安装 Chrome。"
        )
        checks.append({
            "key": "browser",
            "label": "内置 Chromium 浏览器",
            "status": "error",
            "latency_ms": None,
            "message": "未找到 Chromium / Chrome 可执行文件",
            "suggestion": browser_suggestion,
        })

    # 3 & 4. 并发探测 Google 登录与付款中心连通性
    http_results = await asyncio.gather(
        *[_probe_http_endpoint(key, label, url) for key, label, url in GOOGLE_PROBES]
    )
    checks.extend(http_results)

    # 5. 远程桌面 (noVNC) 能力
    is_docker = os.environ.get("ACCOPS_DOCKER") == "1"
    if is_docker:
        has_vnc = bool(shutil.which("x11vnc") and shutil.which("Xvfb"))
        checks.append({
            "key": "remote_desktop",
            "label": "远程桌面 (noVNC 过验证码)",
            "status": "ok" if has_vnc else "warn",
            "latency_ms": None,
            "message": "容器内远程桌面就绪，遇到验证码可随时人工接管"
            if has_vnc
            else "未检测到 x11vnc/Xvfb，可能无法使用网页远程桌面",
            "suggestion": "" if has_vnc else "建议重新构建 backend 镜像以启用远程桌面。",
        })
    else:
        checks.append({
            "key": "remote_desktop",
            "label": "浏览器人工交互",
            "status": "ok",
            "latency_ms": None,
            "message": (
                "桌面客户端已启用本机浏览器人工验证，可从 AccOps 界面聚焦目标窗口"
                if config.DESKTOP
                else "当前为本机运行模式，浏览器会直接在本机桌面弹出"
            ),
            "suggestion": "",
        })

    core_keys = {"database", "browser", "google_accounts", "google_payments"}
    all_core_ok = all(
        item["status"] == "ok" for item in checks if item["key"] in core_keys
    )
    checked_at = datetime.now(UTC).isoformat()

    if all_core_ok:
        runtime_config.set_value("onboarding_env_verified_at", checked_at)

    summary = (
        "全部核心检查已通过，当前设备可以顺畅使用 Google 自动登录与地区检测！"
        if all_core_ok
        else "有检查项未通过，请按下方红色提示排查后再开始登录账号。"
    )

    return {
        "ok": all_core_ok,
        "checked_at": checked_at,
        "summary": summary,
        "checks": checks,
        "onboarding": get_onboarding_state(db),
    }
