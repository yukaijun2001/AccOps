"""自动化操作路由 - Google 登录 / 家庭组管理 (REST 端点)"""
import json
import logging
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from core.constants import (
    ACTION_FAMILY_ACCEPT,
    ACTION_FAMILY_CREATE,
    ACTION_FAMILY_INVITE,
    ACTION_FAMILY_LEAVE,
    ACTION_FAMILY_REMOVE,
)
from deps import verify_token
from models.database import get_db
from models.orm import Account, BrowserProfile
from services.account import update_account_fields
from services.account_abandoned import is_account_abandoned_error
from services.automation import (
    run_accept_family_invite,
    run_auto_login,
    run_change_password,
    run_create_family_group,
    run_discover_family,
    run_enable_google_one_family_sharing,
    run_leave_family_group,
    run_remove_family_member,
    run_send_family_invite,
)
from services.automation.device_signout_batch import (
    DeviceSignoutBatchConflictError,
    DeviceSignoutBatchNotFoundError,
    device_signout_batch_manager,
)
from services.automation.job_manager import automation_job_manager
from services.automation.password_batch import (
    PasswordBatchConflictError,
    PasswordBatchNotFoundError,
    PasswordChangeMode,
    ensure_account_browser_profile,
    password_batch_manager,
)
from services.automation.persistence import (
    decrypt_field,
    handle_login_success,
    save_browser_cookies,
    save_subscription_status,
)
from services.browser import BrowserPoolFullError, browser_manager
from services.group_sync import sync_group_after_action, sync_group_from_discover
from services.password_generator import (
    PASSWORD_DEFAULT_LENGTH,
    PASSWORD_MAX_LENGTH,
    PASSWORD_MIN_LENGTH,
    generate_random_password,
    resolve_target_password,
    validate_password_length,
)

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/automation",
    tags=["自动化"],
    dependencies=[Depends(verify_token)],
)


# ---- 请求模型 ----

class AutoLoginRequest(BaseModel):
    account_id: int


class FamilyInviteRequest(BaseModel):
    account_id: int
    invite_email: str


class FamilyMemberRequest(BaseModel):
    account_id: int
    member_email: str


class AccountActionRequest(BaseModel):
    account_id: int


class GeneratePasswordRequest(BaseModel):
    length: int = Field(default=PASSWORD_DEFAULT_LENGTH, ge=PASSWORD_MIN_LENGTH, le=PASSWORD_MAX_LENGTH)
    count: int = Field(default=1, ge=1, le=50)


class ChangePasswordRequest(BaseModel):
    account_id: int
    mode: PasswordChangeMode = "random_each"
    length: int = Field(default=PASSWORD_DEFAULT_LENGTH, ge=PASSWORD_MIN_LENGTH, le=PASSWORD_MAX_LENGTH)
    new_password: str = ""
    auto_launch_browser: bool = True
    auto_close_browser: bool = True


class BatchChangePasswordRequest(BaseModel):
    account_ids: list[int]
    mode: Literal["random_each", "random_shared", "custom"] = "random_each"
    length: int = Field(default=PASSWORD_DEFAULT_LENGTH, ge=PASSWORD_MIN_LENGTH, le=PASSWORD_MAX_LENGTH)
    new_password: str = ""
    auto_close_browser: bool = True


class RetryPasswordBatchRequest(BaseModel):
    account_ids: list[int] | None = None


class StartDeviceSignoutBatchRequest(BaseModel):
    account_ids: list[int]
    auto_close_browser: bool = True


class RetryDeviceSignoutBatchRequest(BaseModel):
    account_ids: list[int] | None = None


# ---- 工具函数 ----

def _get_profile_id(account_id: int, db: Session) -> int:
    """根据 account_id 获取对应 browser_profile, 要求浏览器已启动"""
    profile = (
        db.query(BrowserProfile)
        .filter(BrowserProfile.account_id == account_id)
        .first()
    )
    if not profile:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="该账号没有浏览器配置, 请先启动浏览器")

    if not browser_manager.is_running(profile.id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="浏览器未启动, 请先启动浏览器")

    return profile.id


# ---- 自动登录 ----

@router.post("/login")
async def auto_login(req: AutoLoginRequest, db: Session = Depends(get_db)):
    """自动登录 Google 账号"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)

    # 从 notes 中提取验证链接
    from services.verification import extract_verification_link
    verification_url = extract_verification_link(account.notes or "") or ""

    result = await run_auto_login(
        profile_id=profile_id,
        email=account.email,
        password=decrypt_field(account.password),
        totp_secret=decrypt_field(account.totp_secret) or "",
        recovery_email=decrypt_field(account.recovery_email) or "",
        verification_url=verification_url,
    )
    # 登录成功后保存 cookies
    if result.success:
        handle_login_success(
            req.account_id,
            profile_id,
            account.email,
            decrypt_field(account.password),
            decrypt_field(account.totp_secret) or "",
            decrypt_field(account.recovery_email) or "",
        )
    return result.to_dict()


# ---- 家庭组操作 ----

@router.post("/family/create")
async def create_family_group(req: AccountActionRequest, db: Session = Depends(get_db)):
    """创建家庭组"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)
    result = await run_create_family_group(profile_id)
    if result.success:
        save_browser_cookies(req.account_id, profile_id)
    if not is_account_abandoned_error(result):
        sync_group_after_action(ACTION_FAMILY_CREATE, req.account_id, result.success, result.message)
    return result.to_dict()


@router.post("/family/invite")
async def send_family_invite(req: FamilyInviteRequest, db: Session = Depends(get_db)):
    """发送家庭组邀请"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)
    result = await run_send_family_invite(profile_id, req.invite_email)
    if is_account_abandoned_error(result):
        return result.to_dict()
    family_created = bool(result.extra and result.extra.get("family_created"))
    if result.success or family_created:
        save_browser_cookies(req.account_id, profile_id)
    if result.success:
        sync_group_after_action(
            ACTION_FAMILY_INVITE,
            req.account_id,
            True,
            result.message,
            {"invite_email": req.invite_email, "family_created": family_created},
        )
    elif family_created:
        sync_group_after_action(
            ACTION_FAMILY_CREATE,
            req.account_id,
            True,
            "自动创建家庭组成功",
        )
    return result.to_dict()


@router.post("/family/accept")
async def accept_family_invite(req: AccountActionRequest, db: Session = Depends(get_db)):
    """接受家庭组邀请"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)
    result = await run_accept_family_invite(profile_id)
    if result.success:
        save_browser_cookies(req.account_id, profile_id)
    if not is_account_abandoned_error(result):
        sync_group_after_action(ACTION_FAMILY_ACCEPT, req.account_id, result.success, result.message)
    return result.to_dict()


@router.post("/family/remove-member")
async def remove_family_member(req: FamilyMemberRequest, db: Session = Depends(get_db)):
    """移除家庭组成员 (需要管理员权限, 可能需要密码 + 2FA 重验证)"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)
    password = decrypt_field(account.password)
    totp_secret = decrypt_field(account.totp_secret) or ""
    result = await run_remove_family_member(profile_id, req.member_email, password=password, totp_secret=totp_secret)
    if result.success:
        save_browser_cookies(req.account_id, profile_id)
    if not is_account_abandoned_error(result):
        sync_group_after_action(ACTION_FAMILY_REMOVE, req.account_id, result.success, result.message, {"member_email": req.member_email})
    return result.to_dict()


@router.post("/family/leave")
async def leave_family_group(req: AccountActionRequest, db: Session = Depends(get_db)):
    """退出/删除家庭组 (管理员删除需要密码 + 2FA 重验证)"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profile_id = _get_profile_id(req.account_id, db)
    password = decrypt_field(account.password)
    totp_secret = decrypt_field(account.totp_secret) or ""
    result = await run_leave_family_group(profile_id, password=password, totp_secret=totp_secret)
    if result.success:
        save_browser_cookies(req.account_id, profile_id)
    if not is_account_abandoned_error(result):
        sync_group_after_action(ACTION_FAMILY_LEAVE, req.account_id, result.success, result.message)
    return result.to_dict()


# ---- 家庭组同步 (纯 HTTP, 不需要浏览器) ----

@router.post("/family/discover")
async def discover_family(req: AccountActionRequest, db: Session = Depends(get_db)):
    """同步家庭组状态 (优先用保存的 cookies, cookies 过期自动登录刷新)"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    # 获取浏览器 profile_id (可选, 用于 cookies 过期时的回退)
    profile = (
        db.query(BrowserProfile)
        .filter(BrowserProfile.account_id == req.account_id)
        .first()
    )
    browser_profile_id = profile.id if profile else None

    # 解密凭证 (用于 cookies 过期时自动登录)
    email = account.email
    password = decrypt_field(account.password)
    totp_secret = decrypt_field(account.totp_secret) or ""
    recovery_email = decrypt_field(account.recovery_email) or ""

    result = await run_discover_family(
        account_id=req.account_id,
        saved_cookies_json=account.cookies_json or "",
        profile_id=browser_profile_id,
        email=email,
        password=password,
        totp_secret=totp_secret,
        recovery_email=recovery_email,
    )

    # 同步分组关系
    if result.success:
        sync_group_from_discover(req.account_id, result)
        # 保存订阅状态
        save_subscription_status(req.account_id, result.subscription_status, result.subscription_expiry)

    return result.to_dict()


@router.post("/family/share-google-one")
async def share_google_one_with_family(req: AccountActionRequest, db: Session = Depends(get_db)):
    """为管理号开启 Share Google One with family（纯 HTTP 优先，浏览器运行中自动兜底）。"""
    account = db.get(Account, req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    profiles = (
        db.query(BrowserProfile)
        .filter(BrowserProfile.account_id == req.account_id)
        .all()
    )
    profile = None
    for p in profiles:
        if browser_manager.is_running(p.id):
            profile = p
            break
    if not profile and profiles:
        profile = profiles[-1]
    profile_id = profile.id if profile else None

    result = await run_enable_google_one_family_sharing(
        account_id=req.account_id,
        saved_cookies_json=account.cookies_json or "",
        profile_id=profile_id,
        email=account.email,
        password=decrypt_field(account.password),
        totp_secret=decrypt_field(account.totp_secret) or "",
        recovery_email=decrypt_field(account.recovery_email) or "",
    )

    if result.success and profile_id is not None and browser_manager.is_running(profile_id):
        save_browser_cookies(req.account_id, profile_id)

    return result.to_dict()


# ---- OAuth 凭证 API ----

@router.get("/oauth/credential/{account_id}")
async def get_oauth_credential(account_id: int, db: Session = Depends(get_db)):
    """获取账号的 OAuth 认证 JSON"""
    account = db.query(Account).get(account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    if not account.oauth_credential_json:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该账号暂无 OAuth 凭证")
    return json.loads(account.oauth_credential_json)


@router.get("/oauth/credential/{account_id}/download")
async def download_oauth_credential(account_id: int, db: Session = Depends(get_db)):
    """下载 OAuth 认证 JSON 文件"""
    account = db.query(Account).get(account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")
    if not account.oauth_credential_json:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="该账号暂无 OAuth 凭证")

    email = account.email or "unknown"
    filename = f"antigravity-{email}.json"
    content = account.oauth_credential_json
    return Response(
        content=content,
        media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ---- 后台托管任务查询与取消 ----

@router.get("/jobs")
async def list_automation_jobs():
    """列出所有运行中及近期完成的自动化任务快照（供页面刷新后恢复进度与日志）。"""
    return {"jobs": automation_job_manager.list_jobs()}


@router.post("/jobs/{account_id}/cancel")
async def cancel_automation_job(account_id: int):
    """显式取消指定账号正在运行的自动化任务。"""
    cancelled = await automation_job_manager.cancel(account_id)
    return {"cancelled": cancelled, "account_id": account_id}


# ---- 修改账号密码（单次 / 批量 / 随机密码生成） ----

@router.post("/password/generate")
async def generate_password(req: GeneratePasswordRequest):
    """生成由随机大小写字母和数字构成的密码（支持调节位数）。"""
    try:
        target_len = validate_password_length(req.length)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    passwords = [generate_random_password(target_len) for _ in range(req.count)]
    return {
        "password": passwords[0],
        "passwords": passwords,
        "length": target_len,
    }


@router.post("/password/change")
async def change_account_password(req: ChangePasswordRequest, db: Session = Depends(get_db)):
    """单个账号直接执行 Google 改密，成功后同步更新数据库密码与 Cookies。"""
    account = db.query(Account).get(req.account_id)
    if not account:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="账号不存在")

    account_email = account.email
    current_password = decrypt_field(account.password)
    totp_secret = decrypt_field(account.totp_secret) or ""
    recovery_email = decrypt_field(account.recovery_email) or ""

    try:
        target_password = resolve_target_password(
            req.mode,
            length=req.length,
            new_password=req.new_password,
            current_password=current_password,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    auto_launched = False
    if req.auto_launch_browser:
        # 进入浏览器启动与数十秒自动化前释放请求级 DB 会话，避免长占数据库连接池。
        close_db = getattr(db, "close", None)
        if callable(close_db):
            close_db()
        profile, was_running = ensure_account_browser_profile(req.account_id)
        profile_id = profile.id
        if not was_running:
            try:
                await browser_manager.launch(profile, headless=False, wait_timeout=60.0)
                auto_launched = True
            except BrowserPoolFullError as exc:
                raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc))
    else:
        profile_id = _get_profile_id(req.account_id, db)
        close_db = getattr(db, "close", None)
        if callable(close_db):
            close_db()

    result = None
    acquire_act = getattr(browser_manager, "acquire_activity", None)
    release_act = getattr(browser_manager, "release_activity", None)
    if callable(acquire_act):
        try:
            acquire_act(profile_id, action="change-password")
        except TypeError:
            acquire_act(profile_id)
    try:
        result = await run_change_password(
            profile_id=profile_id,
            email=account_email,
            current_password=current_password,
            new_password=target_password,
            totp_secret=totp_secret,
            recovery_email=recovery_email,
        )
        if result.success:
            update_account_fields(
                req.account_id,
                password=target_password,
                password_changed_at=datetime.now(UTC),
            )
            save_browser_cookies(req.account_id, profile_id)
        return result.to_dict()
    finally:
        keep_open = bool(result and not result.success and result.extra.get("needs_manual"))
        if callable(release_act):
            release_act(
                profile_id,
                needs_manual=keep_open,
                manual_reason=(result.message if (keep_open and result) else ""),
            )
        if auto_launched and req.auto_close_browser and not keep_open and browser_manager.is_running(profile_id):
            try:
                try:
                    await browser_manager.stop(profile_id, clear_account_job=False)
                except TypeError:
                    await browser_manager.stop(profile_id)
            except Exception:
                pass


@router.post("/password/batch")
async def start_batch_change_password(req: BatchChangePasswordRequest):
    """启动单次或批量修改 Google 账号密码后台任务（刷新页面不中断）。"""
    try:
        batch = password_batch_manager.start_batch(
            account_ids=req.account_ids,
            mode=req.mode,
            length=req.length,
            new_password=req.new_password,
            auto_close_browser=req.auto_close_browser,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return batch.to_snapshot()


@router.get("/password/batch")
async def list_password_batches():
    """查询运行中与近期完成的改密任务快照（供页面刷新后恢复进度与新密码列表）。"""
    return {"batches": password_batch_manager.list_batches()}


@router.get("/password/batch/{batch_id}")
async def get_password_batch(batch_id: str):
    """获取指定批量改密任务的实时进度快照。"""
    batch = password_batch_manager.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="改密任务不存在或已过期")
    return batch.to_snapshot()


@router.post("/password/batch/{batch_id}/cancel")
async def cancel_password_batch(batch_id: str):
    """取消正在进行的批量改密任务。"""
    cancelled = await password_batch_manager.cancel_batch(batch_id)
    return {"cancelled": cancelled, "batch_id": batch_id}


@router.post("/password/batch/{batch_id}/retry")
async def retry_password_batch(batch_id: str, req: RetryPasswordBatchRequest | None = None):
    """沿用原改密批次的模式与密码配置，续跑指定或全部失败/已取消账号。"""
    try:
        batch = password_batch_manager.retry_batch(
            batch_id,
            account_ids=req.account_ids if req else None,
        )
    except PasswordBatchNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except PasswordBatchConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return batch.to_snapshot()


@router.post("/signout-others/batch")
async def start_signout_others_batch(req: StartDeviceSignoutBatchRequest):
    """启动批量登出 Google 其他设备后台任务（刷新页面不中断）。"""
    try:
        batch = device_signout_batch_manager.start_batch(
            account_ids=req.account_ids,
            auto_close_browser=req.auto_close_browser,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return batch.to_snapshot()


@router.get("/signout-others/batch")
async def list_signout_others_batches():
    """查询运行中与近期完成的批量登出任务快照。"""
    return {"batches": device_signout_batch_manager.list_batches()}


@router.get("/signout-others/batch/{batch_id}")
async def get_signout_others_batch(batch_id: str):
    """获取指定批量登出任务的实时进度快照。"""
    batch = device_signout_batch_manager.get_batch(batch_id)
    if batch is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="批量登出任务不存在或已过期")
    return batch.to_snapshot()


@router.post("/signout-others/batch/{batch_id}/cancel")
async def cancel_signout_others_batch(batch_id: str):
    """取消正在进行的批量登出任务。"""
    cancelled = await device_signout_batch_manager.cancel_batch(batch_id)
    return {"cancelled": cancelled, "batch_id": batch_id}


@router.post("/signout-others/batch/{batch_id}/retry")
async def retry_signout_others_batch(
    batch_id: str,
    req: RetryDeviceSignoutBatchRequest | None = None,
):
    """在原批次内续跑指定或全部失败/已取消账号。"""
    try:
        batch = device_signout_batch_manager.retry_batch(
            batch_id,
            account_ids=req.account_ids if req else None,
        )
    except DeviceSignoutBatchNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except DeviceSignoutBatchConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return batch.to_snapshot()
