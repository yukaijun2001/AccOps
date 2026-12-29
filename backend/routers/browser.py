"""浏览器配置路由 - Profile CRUD + 启动/停止"""
import asyncio

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.orm import Session, joinedload

from deps import verify_token
from models.database import get_db
from models.orm import Account, BrowserProfile
from models.schemas import BrowserProfileCreate, BrowserProfileUpdate, GuideFormSubmitRequest
from services import runtime_config
from services.browser import BrowserPoolFullError, browser_manager
from services.guide_form import GuideFormError
from services.storage_maintenance import storage_maintenance

router = APIRouter(
    prefix="/browser-profiles",
    tags=["浏览器配置"],
    dependencies=[Depends(verify_token)],
)


def _to_dict(p: BrowserProfile, running_ids: list) -> dict:
    return {
        "id": p.id,
        "name": p.name,
        "account_id": p.account_id,
        "account_email": p.account.email if p.account else "",
        "proxy_type": p.proxy_type or "",
        "proxy_host": p.proxy_host or "",
        "proxy_port": p.proxy_port,
        "proxy_username": p.proxy_username or "",
        "proxy_password": p.proxy_password or "",
        "user_agent": p.user_agent or "",
        "os_type": p.os_type or "macos",
        "timezone": p.timezone or "",
        "language": p.language or "en-US",
        "screen_width": p.screen_width or 1920,
        "screen_height": p.screen_height or 1080,
        "webrtc_disabled": p.webrtc_disabled if p.webrtc_disabled is not None else True,
        "notes": p.notes or "",
        "status": "running" if p.id in running_ids else "stopped",
        "created_at": p.created_at.isoformat() if p.created_at else None,
        "updated_at": p.updated_at.isoformat() if p.updated_at else None,
    }


# ── 固定路径路由（必须在参数路由 /{profile_id} 之前） ──


@router.get("/storage/stats")
async def get_storage_stats(db: Session = Depends(get_db)):
    """获取浏览器 profile 存储统计（含孤儿目录、过期日志与自动清理状态）"""
    active_ids = {row[0] for row in db.query(BrowserProfile.id).all()}
    stats = await asyncio.to_thread(
        browser_manager.get_storage_stats,
        active_profile_ids=active_ids,
    )
    stats["auto_clean_enabled"] = runtime_config.get_bool("auto_clean_storage")
    stats["last_auto_clean"] = await asyncio.to_thread(storage_maintenance.get_last_record)
    return stats


@router.post("/storage/clean")
async def clean_all_caches(db: Session = Depends(get_db)):
    """清理所有 profile 的 Chromium 缓存、已删除账号孤儿目录与过期日志（保留登录态）"""
    active_ids = {row[0] for row in db.query(BrowserProfile.id).all()}
    result = await asyncio.to_thread(
        browser_manager.clean_all_caches,
        active_profile_ids=active_ids,
        clean_orphans=True,
        orphan_grace_seconds=0.0,
        clean_logs=True,
    )
    await asyncio.to_thread(storage_maintenance.record_cleanup, result, trigger="manual")
    return result


@router.post("/storage/prune-dead")
async def prune_dead_browsers():
    """剔除僵尸浏览器 instance

    适用场景: 用户在桌面手动关闭/强制退出浏览器后, 后端仍记录其为运行中,
    导致清理缓存被跳过 / 启动报 "已在运行中"。该接口主动探活并清理。
    """
    pruned = await asyncio.to_thread(browser_manager.prune_dead_instances)
    return {"pruned_count": len(pruned), "pruned_profile_ids": pruned}


@router.post("/storage/force-clear")
async def force_clear_all_browsers():
    """强制清空所有运行中浏览器记录 (备用兜底)

    使用场景: 用户已在桌面强制关闭多个浏览器, 但探活因 PID 复用等边界问题
    未能识别为僵尸。此端点直接清空内存中所有 instance 记录, 后端立即回到
    "无浏览器运行" 状态。
    """
    return await asyncio.to_thread(browser_manager.force_clear_all)


@router.get("/pool")
async def get_browser_pool_status():
    """获取浏览器并发池状态、各运行实例 RSS 与容器内存水位。"""
    return await asyncio.to_thread(browser_manager.get_pool_summary)


@router.post("/pool/reclaim-idle")
async def reclaim_idle_browsers_now():
    """手动触发一次空闲浏览器回收（仅关闭空闲或人工等待超时的浏览器，回收前保存 Cookies）。"""
    return await browser_manager.reclaim_idle_browsers(force_pressure=True)


@router.get("/by-account/{account_id}/page-state")
async def get_account_browser_page_state(account_id: int, db: Session = Depends(get_db)):
    """实时识别指定账号运行中浏览器的当前页面与所处业务流程（零副作用只读）。"""
    state = await asyncio.to_thread(browser_manager.inspect_page_state_by_account, account_id)
    if state.get("running"):
        return state
    profiles = (
        db.query(BrowserProfile.id)
        .filter(BrowserProfile.account_id == account_id)
        .all()
    )
    for (pid,) in profiles:
        if browser_manager.is_running(pid):
            return await asyncio.to_thread(browser_manager.inspect_page_state, pid)
    return state


# ── 集合路由 ──


@router.get("")
async def list_profiles(db: Session = Depends(get_db)):
    """获取所有浏览器配置"""
    profiles = (
        db.query(BrowserProfile)
        .outerjoin(Account)
        .order_by(BrowserProfile.id)
        .all()
    )
    running_ids = browser_manager.get_running_ids()
    return {"profiles": [_to_dict(p, running_ids) for p in profiles]}


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_profile(data: BrowserProfileCreate, db: Session = Depends(get_db)):
    """创建浏览器配置"""
    if data.account_id:
        account = db.query(Account).get(data.account_id)
        if not account:
            raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="关联账号不存在")

    profile = BrowserProfile(**data.model_dump())
    db.add(profile)
    db.commit()
    db.refresh(profile)
    return {"id": profile.id, "message": "配置创建成功"}


# ── 参数路由 /{profile_id} ──


@router.get("/{profile_id}")
async def get_profile(profile_id: int, db: Session = Depends(get_db)):
    """获取单个浏览器配置"""
    p = db.query(BrowserProfile).get(profile_id)
    if not p:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="配置不存在")
    running_ids = browser_manager.get_running_ids()
    return _to_dict(p, running_ids)


@router.put("/{profile_id}")
async def update_profile(
    profile_id: int,
    data: BrowserProfileUpdate,
    db: Session = Depends(get_db),
):
    """更新浏览器配置"""
    profile = db.query(BrowserProfile).get(profile_id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="配置不存在")

    if browser_manager.is_running(profile_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="浏览器运行中, 请先停止再修改")

    for key, value in data.model_dump().items():
        setattr(profile, key, value)
    db.commit()
    return {"message": "配置更新成功"}


@router.delete("/{profile_id}")
async def delete_profile(profile_id: int, db: Session = Depends(get_db)):
    """删除浏览器配置"""
    profile = db.query(BrowserProfile).get(profile_id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="配置不存在")

    if browser_manager.is_running(profile_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="浏览器运行中, 请先停止再删除")

    db.delete(profile)
    db.commit()

    # 清理浏览器数据目录
    try:
        browser_manager.delete_profile_data(profile_id)
    except Exception:
        pass

    return {"message": "配置已删除"}


@router.post("/{profile_id}/launch")
async def launch_browser(profile_id: int):
    """启动浏览器"""
    from models.database import get_db_session

    with get_db_session() as db:
        profile = (
            db.query(BrowserProfile)
            .options(joinedload(BrowserProfile.account))
            .filter(BrowserProfile.id == profile_id)
            .first()
        )
        if not profile:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="配置不存在")
        _ = profile.account
        db.expunge_all()

    try:
        instance = await browser_manager.launch(profile)
        return {"message": "浏览器已启动", "profile_id": instance.profile_id}
    except BrowserPoolFullError as e:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"启动失败: {e}")


@router.post("/{profile_id}/stop")
async def stop_browser(profile_id: int):
    """停止浏览器"""
    try:
        await browser_manager.stop(profile_id)
        return {"message": "浏览器已停止"}
    except RuntimeError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))


@router.get("/{profile_id}/status")
async def get_browser_status(profile_id: int):
    """获取浏览器运行状态"""
    return browser_manager.get_status(profile_id)


@router.get("/{profile_id}/page-state")
async def get_browser_page_state(profile_id: int):
    """实时识别指定浏览器配置当前页面与所处业务流程（零副作用只读）。"""
    return await asyncio.to_thread(browser_manager.inspect_page_state, profile_id)


@router.get("/{profile_id}/form-state")
async def get_browser_form_state(profile_id: int):
    """读取当前页面是否需要人工补填字段；不返回页面中已有的值。"""
    return await asyncio.to_thread(browser_manager.inspect_guide_form, profile_id)


@router.post("/{profile_id}/form-submit")
async def submit_browser_form(profile_id: int, data: GuideFormSubmitRequest):
    """把表单值一次写入当前页面；请求值不持久化、不写入日志。"""
    try:
        return await asyncio.to_thread(
            browser_manager.submit_guide_form,
            profile_id,
            step_key=data.step_key,
            values=data.values,
            submit=data.submit,
        )
    except GuideFormError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@router.post("/{profile_id}/focus")
async def focus_browser(profile_id: int):
    """将运行中的浏览器窗口置顶聚焦，便于在 noVNC 中操作。"""
    if not browser_manager.is_running(profile_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="浏览器未在运行")
    focused = await asyncio.to_thread(browser_manager.focus_window, profile_id)
    return {"focused": focused, "profile_id": profile_id}


@router.delete("/{profile_id}/data")
async def clear_profile_data(profile_id: int, db: Session = Depends(get_db)):
    """清除浏览器数据（保留配置记录）"""
    profile = db.query(BrowserProfile).get(profile_id)
    if not profile:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="配置不存在")

    if browser_manager.is_running(profile_id):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="浏览器运行中, 请先停止再清除数据")

    try:
        browser_manager.delete_profile_data(profile_id)
        return {"message": "浏览器数据已清除"}
    except Exception as e:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=f"清除失败: {e}")
