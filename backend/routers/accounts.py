"""账号路由 - 账号 CRUD、标签查询、TOTP、批量导入"""
import asyncio
import re
import time
from datetime import UTC, datetime
from typing import Literal

import pyotp
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel

from core.parsing import parse_int_list
from deps import get_account_service, verify_token
from models.schemas import (
    AccountCreate,
    AccountImportRequest,
    AccountStatusUpdate,
    AccountUpdate,
)
from services.account import (
    IMPORT_CHUNK_SIZE,
    AccountService,
    format_account_export_line,
)
from services.account_import_parser import parse_account_import_line
from services.recharge_probe import batch_probe_recharges, probe_account_recharge
from services.region import batch_probe_regions, batch_set_manual_region, probe_account_region

router = APIRouter(prefix="/accounts", tags=["账号"], dependencies=[Depends(verify_token)])

_FILENAME_UNSAFE_RE = re.compile(r'[\\/:*?"<>|\r\n]+')
MAX_IMPORT_LINES = 5000
MAX_IMPORT_DETAILS = 200
EXPORT_STREAM_BATCH_LINES = 200


def _build_export_filename(
    total: int,
    *,
    has_subset: bool,
    single_email: str | None = None,
) -> str:
    ts = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    if has_subset and total == 1:
        safe_email = _FILENAME_UNSAFE_RE.sub("_", single_email or "account")[:60]
        return f"account-{safe_email}-{ts}.txt"
    prefix = "accounts" if has_subset else "accounts-all"
    return f"{prefix}-{total}-{ts}.txt"


@router.get("")
def list_accounts(
    search: str = "",
    page: int = 1,
    page_size: int = 20,
    owner_only: bool = False,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    tag_ids: str = "",
    region: str = "",
    family_role: str = "",
    family_group_id: int | None = None,
    view_mode: str = "flat",
    svc: AccountService = Depends(get_account_service),
):
    """获取账号列表（支持搜索/筛选/分页/排序/标签/家庭组/视图模式）"""
    parsed_tag_ids = parse_int_list(tag_ids)
    if (view_mode or "").strip().lower() == "grouped":
        return svc.get_grouped(
            search=search,
            page=page,
            page_size=page_size,
            owner_only=owner_only,
            sort_by=sort_by,
            sort_order=sort_order,
            tag_ids=parsed_tag_ids or None,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
    accounts, total = svc.get_all(
        search,
        page,
        page_size,
        owner_only,
        sort_by,
        sort_order,
        tag_ids=parsed_tag_ids or None,
        region=region,
        family_role=family_role,
        family_group_id=family_group_id,
    )
    return {"accounts": accounts, "total": total, "page": page, "page_size": page_size}


@router.get("/available")
def list_available_accounts(
    search: str = "",
    svc: AccountService = Depends(get_account_service),
):
    """获取未加入家庭组的可用账号（仅返回 id + email，供邀请选择）"""
    accounts = svc.get_available(search)
    return {"accounts": accounts}


@router.get("/export")
def export_accounts(
    format: Literal["txt", "json"] = "txt",
    account_ids: str = "",
    search: str = "",
    owner_only: bool = False,
    sort_by: str = "created_at",
    sort_order: str = "desc",
    tag_ids: str = "",
    region: str = "",
    family_role: str = "",
    family_group_id: int | None = None,
    svc: AccountService = Depends(get_account_service),
):
    """导出全量或指定范围账号（实时读取数据库最新密码，一行一个：邮箱----密码----2FA密钥）。"""
    parsed_account_ids = parse_int_list(account_ids)
    parsed_tag_ids = parse_int_list(tag_ids)

    if format == "json":
        rows = svc.list_for_export(
            account_ids=parsed_account_ids or None,
            search=search,
            owner_only=owner_only,
            sort_by=sort_by,
            sort_order=sort_order,
            tag_ids=parsed_tag_ids or None,
            region=region,
            family_role=family_role,
            family_group_id=family_group_id,
        )
        return JSONResponse(
            content={"accounts": rows, "total": len(rows)},
            headers={"Cache-Control": "no-store"},
        )

    total, first_email, row_iter = svc.count_and_iter_for_export(
        account_ids=parsed_account_ids or None,
        search=search,
        owner_only=owner_only,
        sort_by=sort_by,
        sort_order=sort_order,
        tag_ids=parsed_tag_ids or None,
        region=region,
        family_role=family_role,
        family_group_id=family_group_id,
    )
    has_subset = bool(
        parsed_account_ids
        or search
        or owner_only
        or parsed_tag_ids
        or (region and region != "all")
        or family_role
        or family_group_id is not None
    )
    filename = _build_export_filename(
        total,
        has_subset=has_subset,
        single_email=first_email,
    )

    def _stream_txt():
        buf: list[str] = []
        emitted_any = False
        for row in row_iter:
            buf.append(
                format_account_export_line(
                    row["email"],
                    row["password"],
                    row["totp_secret"],
                )
            )
            if len(buf) >= EXPORT_STREAM_BATCH_LINES:
                chunk = "\n".join(buf)
                yield chunk if not emitted_any else "\n" + chunk
                emitted_any = True
                buf.clear()
        if buf:
            chunk = "\n".join(buf)
            yield chunk if not emitted_any else "\n" + chunk

    return StreamingResponse(
        _stream_txt(),
        media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Export-Count": str(total),
            "Cache-Control": "no-store",
        },
    )


@router.get("/{account_id}")
def get_account(account_id: int, svc: AccountService = Depends(get_account_service)):
    """获取单个账号"""
    account = svc.get_by_id(account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return account


@router.post("", status_code=status.HTTP_201_CREATED)
def create_account(
    data: AccountCreate,
    svc: AccountService = Depends(get_account_service),
):
    """创建账号"""
    try:
        account_id = svc.create(
            email=data.email,
            password=data.password,
            recovery_email=data.recovery_email,
            totp_secret=data.totp_secret,
            family_group_id=data.group_id,
            notes=data.notes,
            tag_ids=data.tag_ids,
            region_code=data.region_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return {"id": account_id, "message": "账号创建成功"}


@router.post("/import", status_code=status.HTTP_201_CREATED)
def import_accounts(
    data: AccountImportRequest,
    svc: AccountService = Depends(get_account_service),
):
    """批量导入账号

    支持多种格式 (用 ---- 分隔), 智能识别字段类型:
    - 格式1: 邮箱----密码----辅助邮箱----2FA密钥----短信验证链接
    - 格式2: 邮箱----密码----辅助邮箱----webhook链接
    - 格式3: 邮箱----密码----辅助邮箱
    - 格式4: 邮箱----密码

    字段识别规则 (第3个字段起):
    - 含 @ → 辅助邮箱
    - 以 http:// 或 https:// 开头 → 链接 (记录到备注)
    - 其他 → 2FA 密钥
    """
    lines = [line.strip() for line in data.text.strip().splitlines() if line.strip()]
    if not lines:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="导入内容为空")
    if len(lines) > MAX_IMPORT_LINES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"单次最多导入 {MAX_IMPORT_LINES} 条账号，当前 {len(lines)} 条，请分批导入",
        )

    parse_failed_count = 0
    batch_dup_count = 0
    parse_failed_details: list[dict] = []
    batch_dup_details: list[dict] = []
    parsed_rows: list[dict] = []
    seen_emails: set[str] = set()

    for line in lines:
        try:
            parsed = parse_account_import_line(
                line,
                default_notes=data.notes or "",
            )
        except ValueError as exc:
            parse_failed_count += 1
            if len(parse_failed_details) < MAX_IMPORT_DETAILS:
                parse_failed_details.append({"line": line, "status": "failed", "reason": str(exc)})
            continue

        email_key = parsed.email.lower()
        if email_key in seen_emails:
            batch_dup_count += 1
            if len(batch_dup_details) < MAX_IMPORT_DETAILS:
                batch_dup_details.append(
                    {"email": parsed.email, "status": "skipped", "reason": "导入内容中邮箱重复"}
                )
            continue

        seen_emails.add(email_key)
        parsed_rows.append(
            {
                "email": parsed.email,
                "password": parsed.password,
                "recovery_email": parsed.recovery_email,
                "totp_secret": parsed.totp_secret,
                "notes": parsed.notes,
            }
        )

    bulk_result = svc.bulk_import(
        parsed_rows,
        chunk_size=IMPORT_CHUNK_SIZE,
        max_details=MAX_IMPORT_DETAILS,
    )

    total_success = bulk_result["success"]
    total_skipped = batch_dup_count + bulk_result["skipped"]
    total_failed = parse_failed_count + bulk_result["failed"]

    db_failed = [d for d in bulk_result["details"] if d.get("status") == "failed"]
    db_skipped = [d for d in bulk_result["details"] if d.get("status") == "skipped"]
    db_success = [d for d in bulk_result["details"] if d.get("status") == "success"]

    details: list[dict] = []
    for bucket in (parse_failed_details, db_failed, batch_dup_details, db_skipped, db_success):
        remaining = MAX_IMPORT_DETAILS - len(details)
        if remaining <= 0:
            break
        details.extend(bucket[:remaining])

    total_lines = len(lines)
    details_truncated = total_lines > MAX_IMPORT_DETAILS

    return {
        "message": f"导入完成: 成功 {total_success}, 跳过 {total_skipped}, 失败 {total_failed}",
        "success": total_success,
        "skipped": total_skipped,
        "failed": total_failed,
        "total_lines": total_lines,
        "details_truncated": details_truncated,
        "details": details,
    }


class BatchTagsRequest(BaseModel):
    account_ids: list[int]
    tag_ids: list[int]
    mode: Literal["add", "replace", "remove"] = "add"
    replace_from_id: int | None = None


class BatchDeleteRequest(BaseModel):
    account_ids: list[int]


@router.post("/batch-delete")
def batch_delete_accounts(
    data: BatchDeleteRequest,
    svc: AccountService = Depends(get_account_service),
):
    """批量删除选中的账号（同一事务内删除账号及其本地关联关系）"""
    if not data.account_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="account_ids 不能为空")
    if any(account_id <= 0 for account_id in data.account_ids):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="account_ids 只能包含正整数",
        )
    result = svc.delete_many(data.account_ids)
    deleted_ids = result["deleted_ids"]
    missing_ids = result["missing_ids"]
    deleted_count = len(deleted_ids)
    missing_count = len(missing_ids)
    if deleted_count == 0:
        message = "所选账号不存在或已被删除"
    elif missing_count > 0:
        message = f"已删除 {deleted_count} 个账号，另有 {missing_count} 个账号不存在或已被删除"
    else:
        message = f"已删除 {deleted_count} 个账号"
    return {
        "message": message,
        "deleted_count": deleted_count,
        "deleted_ids": deleted_ids,
        "missing_count": missing_count,
        "missing_ids": missing_ids,
    }


@router.post("/batch-tags")
def batch_update_tags(
    data: BatchTagsRequest,
    svc: AccountService = Depends(get_account_service),
):
    """批量更新账号标签（add=追加 / replace=A→B替换 / remove=移除）"""
    if not data.account_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="account_ids 不能为空")
    if not data.tag_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="tag_ids 不能为空")
    if data.mode == "replace" and not data.replace_from_id:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="替换模式需要指定原标签")
    count = svc.batch_update_tags(data.account_ids, data.tag_ids, data.mode, data.replace_from_id)
    labels = {"add": "添加", "replace": "替换", "remove": "移除"}
    return {"message": f"已{labels[data.mode]}标签，影响 {count} 个账号", "count": count}


class BatchRegionRequest(BaseModel):
    account_ids: list[int]
    region_code: str = "US"


@router.post("/batch-region")
def batch_update_region(
    data: BatchRegionRequest,
    svc: AccountService = Depends(get_account_service),
):
    """批量手动标记账号地区（region_code 为空字符串时清除地区标记）"""
    if not data.account_ids:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="account_ids 不能为空")
    try:
        count = batch_set_manual_region(svc.db, data.account_ids, data.region_code)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    code = (data.region_code or "").strip().upper()
    msg = f"已清除 {count} 个账号的地区标记" if not code else f"已将 {count} 个账号手动标记为 {code}"
    return {"message": msg, "count": count, "region_code": code}


class CheckRegionRequest(BaseModel):
    account_ids: list[int] | None = None
    only_unknown: bool = True


class CheckRechargeRequest(BaseModel):
    account_ids: list[int] | None = None
    only_unknown: bool = True


@router.post("/check-recharge")
async def check_accounts_recharge(data: CheckRechargeRequest):
    """批量检测账号是否能弹出 Ultra 20x 的添加支付方式页面。"""
    return await batch_probe_recharges(
        account_ids=data.account_ids or None,
        only_unknown=data.only_unknown,
    )


@router.post("/check-region")
async def check_accounts_region(data: CheckRegionRequest):
    """批量纯 HTTP 探测账号 Google Payments 地区（无需浏览器、无需填卡）"""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None,
        lambda: batch_probe_regions(
            account_ids=data.account_ids or None,
            only_unknown=data.only_unknown,
        ),
    )


@router.post("/{account_id}/check-region")
async def check_single_account_region(
    account_id: int,
    svc: AccountService = Depends(get_account_service),
):
    """单个账号纯 HTTP 探测 Google Payments 地区"""
    if not svc.get_by_id(account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, probe_account_region, account_id)


@router.post("/{account_id}/check-recharge")
async def check_single_account_recharge(
    account_id: int,
    svc: AccountService = Depends(get_account_service),
):
    """单个账号检测 Ultra 20x 充值支持。"""
    if not svc.get_by_id(account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return await probe_account_recharge(account_id)


@router.put("/{account_id}")
def update_account(
    account_id: int,
    data: AccountUpdate,
    svc: AccountService = Depends(get_account_service),
):
    """更新账号"""
    try:
        svc.update(
            account_id=account_id,
            email=data.email,
            password=data.password,
            recovery_email=data.recovery_email,
            totp_secret=data.totp_secret,
            family_group_id=data.group_id,
            notes=data.notes,
            tag_ids=data.tag_ids,
            region_code=data.region_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return {"message": "账号更新成功"}


@router.delete("/{account_id}")
def delete_account(account_id: int, svc: AccountService = Depends(get_account_service)):
    """删除账号"""
    if not svc.delete(account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return {"message": "账号删除成功"}


@router.post("/{account_id}/mark-unusable")
def mark_unusable(account_id: int, svc: AccountService = Depends(get_account_service)):
    """手动标记账号为「无法使用」"""
    if not svc.mark_unusable(account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return {"message": "已标记为无法使用"}


@router.post("/{account_id}/clear-status")
def clear_status(account_id: int, svc: AccountService = Depends(get_account_service)):
    """清除状态标记，恢复正常"""
    if not svc.clear_status(account_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return {"message": "已恢复正常状态"}


@router.put("/{account_id}/status")
def set_account_status(
    account_id: int,
    data: AccountStatusUpdate,
    svc: AccountService = Depends(get_account_service),
):
    """手动设置账号状态（正常 / 无法使用 / 已退组 / 废弃号）"""
    try:
        updated = svc.set_status(account_id, data.status)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    return {"message": "账号状态已更新", "status": data.status}


@router.get("/{account_id}/totp")
def get_totp_code(account_id: int, svc: AccountService = Depends(get_account_service)):
    """获取账号的 TOTP 验证码"""
    account = svc.get_by_id(account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    if not account.get("totp_secret"):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该账号未设置2FA密钥")

    try:
        totp = pyotp.TOTP(account["totp_secret"].replace(' ', ''))
        code = totp.now()
        remaining = 30 - (int(time.time()) % 30)
        return {"code": code, "remaining": remaining, "formatted": f"{code[:3]} {code[3:]}"}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=f"生成验证码失败: {e}")
