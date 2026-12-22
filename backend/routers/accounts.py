"""账号路由 - 账号 CRUD、标签查询、TOTP、批量导入"""
import asyncio
import time
from typing import Literal

import pyotp
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel

from core.parsing import parse_int_list
from deps import get_account_service, verify_token
from models.schemas import AccountCreate, AccountImportRequest, AccountUpdate
from services.account import AccountService
from services.account_import_parser import parse_account_import_line
from services.region import batch_probe_regions, batch_set_manual_region, probe_account_region

router = APIRouter(prefix="/accounts", tags=["账号"], dependencies=[Depends(verify_token)])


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

    results = {"success": 0, "skipped": 0, "failed": 0, "details": []}

    for line in lines:
        try:
            parsed = parse_account_import_line(
                line,
                default_notes=data.notes or "",
            )
        except ValueError as exc:
            results["failed"] += 1
            results["details"].append({"line": line, "status": "failed", "reason": str(exc)})
            continue

        # 检查邮箱是否已存在
        existing = svc.find_by_email(parsed.email)
        if existing:
            results["skipped"] += 1
            results["details"].append({"email": parsed.email, "status": "skipped", "reason": "邮箱已存在"})
            continue

        try:
            account_id = svc.create(
                email=parsed.email,
                password=parsed.password,
                recovery_email=parsed.recovery_email,
                totp_secret=parsed.totp_secret,
                notes=parsed.notes,
            )
            results["success"] += 1
            results["details"].append({"email": parsed.email, "status": "success", "id": account_id})
        except Exception as e:
            results["failed"] += 1
            results["details"].append({"email": parsed.email, "status": "failed", "reason": str(e)})

    return {
        "message": f"导入完成: 成功 {results['success']}, 跳过 {results['skipped']}, 失败 {results['failed']}",
        **results,
    }


class BatchTagsRequest(BaseModel):
    account_ids: list[int]
    tag_ids: list[int]
    mode: Literal["add", "replace", "remove"] = "add"
    replace_from_id: int | None = None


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
