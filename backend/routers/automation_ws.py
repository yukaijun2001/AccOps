"""自动化操作 - WebSocket handler + 批量登录"""
import asyncio
import json
import logging
import queue

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from core.constants import (
    ACTION_FAMILY_ACCEPT,
    ACTION_FAMILY_BATCH_INVITE,
    ACTION_FAMILY_BATCH_REMOVE,
    ACTION_FAMILY_CREATE,
    ACTION_FAMILY_DISCOVER,
    ACTION_FAMILY_INVITE,
    ACTION_FAMILY_LEAVE,
    ACTION_FAMILY_REMOVE,
    ACTION_FAMILY_SWAP,
    ACTION_LOGIN,
    ACTION_OAUTH,
    ACTION_PAYMENTS_COUNTRY,
    ACTION_PHONE_VERIFY,
)
from models.database import get_db_session
from models.orm import Account, BrowserProfile
from services.automation import (
    CancellationToken,
    CancelledError,
    discover_family_by_cookies,
    run_accept_family_invite,
    run_auto_login,
    run_change_payments_country,
    run_create_family_group,
    run_leave_family_group,
    run_oauth,
    run_phone_verify,
    run_remove_family_member,
    run_send_family_invite,
)
from services.automation.job_manager import (
    AutomationJob,
    JobAlreadyRunningError,
    automation_job_manager,
)
from services.automation.orchestrator.swap import handle_family_swap
from services.automation.persistence import (
    decrypt_field,
    handle_login_success,
    save_browser_cookies,
    save_oauth_credential,
    save_subscription_status,
)
from services.automation.ws_helpers import (
    create_step_handler,
    drain_task_queue,
    get_task_result,
)
from services.browser import browser_manager
from services.group_sync import sync_group_after_action, sync_group_from_discover
from services.payment_profile import (
    get_payment_profile,
    is_profile_configured,
    profile_to_runtime_config,
)
from services.region import probe_region_after_cookies_saved

logger = logging.getLogger(__name__)


async def _run_batch_operation(
    sink,
    msg_queue: queue.Queue,
    items: list[str],
    action_label: str,
    summary_label: str,
    task_factory,
    cancel_token: CancellationToken,
    on_success,
    on_failure=None,
) -> bool:
    """执行批量自动化操作。"""
    total = len(items)
    success_count = 0
    fail_list = []
    fail_error_codes: set[str] = set()

    for index, item in enumerate(items):
        if cancel_token.is_cancelled:
            return False
        on_step = create_step_handler(msg_queue, index * 100)
        on_step({
            "type": "step",
            "name": f"--- {action_label} {item} ({index + 1}/{total}) ---",
            "status": "info",
            "message": item,
        })

        task = asyncio.ensure_future(task_factory(item, on_step))
        if not await drain_task_queue(sink, msg_queue, task, cancel_token):
            return False

        result, error_message = get_task_result(task)
        if result and result.success:
            success_count += 1
            on_success(item, result)
        else:
            if on_failure is not None:
                on_failure(item, result)
            if result and getattr(result, "error_code", None) is not None:
                fail_error_codes.add(result.error_code.value)
            fail_list.append(f"{item}: {result.message if result else error_message}")

    if fail_list:
        summary = f"{summary_label}: 成功 {success_count}/{total}, 失败: {'; '.join(fail_list)}"
        payload = {
            "type": "result",
            "success": success_count > 0,
            "message": summary,
            "duration_ms": 0,
        }
        if success_count == 0 and len(fail_error_codes) == 1:
            payload["error_code"] = next(iter(fail_error_codes))
        await sink.send_json(payload)
    else:
        await sink.send_json({
            "type": "result",
            "success": True,
            "message": f"{summary_label}: 全部成功 ({total})",
            "duration_ms": 0,
        })

    return True


def _prepare_job_context(account_id: int, action: str, data: dict) -> tuple[dict | None, str | None]:
    """在启动后台任务前校验参数与浏览器状态，返回 (ctx, error_message)。"""
    if action == ACTION_FAMILY_INVITE and not data.get("invite_email", ""):
        return None, "缺少 invite_email"
    if action == ACTION_FAMILY_BATCH_INVITE:
        invite_emails = [e.strip() for e in str(data.get("invite_emails", "")).split(",") if e.strip()]
        if not invite_emails:
            return None, "缺少邀请邮箱"
    if action == ACTION_FAMILY_REMOVE and not data.get("member_email", ""):
        return None, "缺少 member_email"
    if action == ACTION_FAMILY_BATCH_REMOVE:
        member_emails = [e.strip() for e in str(data.get("member_emails", "")).split(",") if e.strip()]
        if not member_emails:
            return None, "缺少成员邮箱"
    if action == ACTION_PHONE_VERIFY and not data.get("validation_url", ""):
        return None, "缺少 validation_url"

    supported_actions = {
        ACTION_LOGIN,
        ACTION_FAMILY_CREATE,
        ACTION_FAMILY_INVITE,
        ACTION_FAMILY_BATCH_INVITE,
        ACTION_FAMILY_ACCEPT,
        ACTION_FAMILY_REMOVE,
        ACTION_FAMILY_BATCH_REMOVE,
        ACTION_FAMILY_LEAVE,
        ACTION_FAMILY_DISCOVER,
        ACTION_OAUTH,
        ACTION_PHONE_VERIFY,
        ACTION_PAYMENTS_COUNTRY,
        ACTION_FAMILY_SWAP,
    }
    if action not in supported_actions:
        return None, f"未知操作: {action}"

    with get_db_session() as db:
        account = db.query(Account).filter(Account.id == account_id).first()
        if not account:
            return None, "账号不存在"

        profiles = (
            db.query(BrowserProfile)
            .filter(BrowserProfile.account_id == account_id)
            .all()
        )
        profile = None
        for p in profiles:
            if browser_manager.is_running(p.id):
                profile = p
                break
        if not profile and profiles:
            profile = profiles[-1]

        if action in (ACTION_FAMILY_DISCOVER, ACTION_FAMILY_SWAP, "login"):
            profile_id = profile.id if profile else None
        elif not profile or not browser_manager.is_running(profile.id):
            return None, f"浏览器未启动 (action={action})"
        else:
            profile_id = profile.id

        payment_config = None
        if action == ACTION_PAYMENTS_COUNTRY:
            payment_profile = get_payment_profile(db, account_id)
            if not is_profile_configured(payment_profile):
                return None, "请先配置美国账单地址和银行卡"
            payment_config = profile_to_runtime_config(payment_profile)

        from services.verification import extract_verification_link

        return {
            "account_id": account_id,
            "profile_id": profile_id,
            "email": account.email,
            "password": decrypt_field(account.password),
            "totp_secret": decrypt_field(account.totp_secret) or "",
            "recovery_email": decrypt_field(account.recovery_email) or "",
            "payment_config": payment_config,
            "verification_url": extract_verification_link(account.notes or "") or "",
            "data": dict(data),
        }, None


async def _execute_automation_job(job: AutomationJob, action: str, ctx: dict) -> None:
    """在独立后台任务中执行完整自动化流程与结果落库（不依赖前端 WS 存活）。"""
    account_id = ctx["account_id"]
    profile_id = ctx["profile_id"]
    email = ctx["email"]
    password = ctx["password"]
    totp_secret = ctx["totp_secret"]
    recovery_email = ctx["recovery_email"]
    payment_config = ctx["payment_config"]
    verification_url = ctx["verification_url"]
    data = ctx["data"]

    msg_queue: queue.Queue = queue.Queue()
    cancel_token = job.cancel_token
    on_step = create_step_handler(msg_queue)

    task = None
    if action == ACTION_LOGIN:
        task = asyncio.ensure_future(
            run_auto_login(
                profile_id,
                email,
                password,
                totp_secret,
                recovery_email,
                verification_url,
                on_step=on_step,
                cancel_token=cancel_token,
            )
        )
    elif action == ACTION_FAMILY_CREATE:
        task = asyncio.ensure_future(
            run_create_family_group(profile_id, on_step=on_step, cancel_token=cancel_token)
        )
    elif action == ACTION_FAMILY_INVITE:
        invite_email = data.get("invite_email", "")
        task = asyncio.ensure_future(
            run_send_family_invite(profile_id, invite_email, on_step=on_step, cancel_token=cancel_token)
        )
    elif action == ACTION_FAMILY_BATCH_INVITE:
        invite_emails = [e.strip() for e in str(data.get("invite_emails", "")).split(",") if e.strip()]

        def _on_invite_success(invite_email, result):
            save_browser_cookies(account_id, profile_id)
            sync_group_after_action(
                ACTION_FAMILY_INVITE,
                account_id,
                True,
                result.message,
                {
                    "invite_email": invite_email,
                    "family_created": bool(result.extra and result.extra.get("family_created")),
                },
            )

        def _on_invite_failure(_invite_email, result):
            if result and getattr(result, "extra", None) and result.extra.get("family_created"):
                save_browser_cookies(account_id, profile_id)
                sync_group_after_action(
                    ACTION_FAMILY_CREATE,
                    account_id,
                    True,
                    "自动创建家庭组成功",
                )

        await _run_batch_operation(
            sink=job,
            msg_queue=msg_queue,
            items=invite_emails,
            action_label="邀请",
            summary_label="批量邀请完成",
            task_factory=lambda invite_email, step_handler: run_send_family_invite(
                profile_id,
                invite_email,
                on_step=step_handler,
                cancel_token=cancel_token,
            ),
            cancel_token=cancel_token,
            on_success=_on_invite_success,
            on_failure=_on_invite_failure,
        )
        return
    elif action == ACTION_FAMILY_ACCEPT:
        task = asyncio.ensure_future(
            run_accept_family_invite(profile_id, on_step=on_step, cancel_token=cancel_token)
        )
    elif action == ACTION_FAMILY_REMOVE:
        member_email = data.get("member_email", "")
        task = asyncio.ensure_future(
            run_remove_family_member(
                profile_id,
                member_email,
                password,
                totp_secret,
                on_step=on_step,
                cancel_token=cancel_token,
            )
        )
    elif action == ACTION_FAMILY_BATCH_REMOVE:
        member_emails = [e.strip() for e in str(data.get("member_emails", "")).split(",") if e.strip()]
        await _run_batch_operation(
            sink=job,
            msg_queue=msg_queue,
            items=member_emails,
            action_label="移除",
            summary_label="批量移除完成",
            task_factory=lambda member_email, step_handler: run_remove_family_member(
                profile_id,
                member_email,
                password,
                totp_secret,
                on_step=step_handler,
                cancel_token=cancel_token,
            ),
            cancel_token=cancel_token,
            on_success=lambda member_email, result: sync_group_after_action(
                ACTION_FAMILY_REMOVE,
                account_id,
                True,
                result.message,
                {"member_email": member_email},
            ),
        )
        return
    elif action == ACTION_FAMILY_LEAVE:
        task = asyncio.ensure_future(
            run_leave_family_group(profile_id, password, totp_secret, on_step=on_step, cancel_token=cancel_token)
        )
    elif action == ACTION_FAMILY_DISCOVER:
        with get_db_session() as db_d:
            acc_d = db_d.query(Account).filter(Account.id == account_id).first()
            saved_cookies = acc_d.cookies_json if acc_d else ""

        loop = asyncio.get_running_loop()
        dr = await loop.run_in_executor(
            None,
            discover_family_by_cookies,
            account_id,
            saved_cookies or "",
            profile_id,
            email,
            password,
            totp_secret,
            recovery_email,
        )

        if dr and dr.success:
            sync_group_from_discover(account_id, dr)
            save_subscription_status(account_id, dr.subscription_status, dr.subscription_expiry)
            await loop.run_in_executor(None, probe_region_after_cookies_saved, account_id)
        await job.send_json({
            "type": "result",
            "success": dr.success if dr else False,
            "message": dr.message if dr else "未知错误",
            "duration_ms": 0,
        })
        return
    elif action == ACTION_OAUTH:
        task = asyncio.ensure_future(
            run_oauth(profile_id, on_step=on_step, password=password, totp_secret=totp_secret, cancel_token=cancel_token)
        )
    elif action == ACTION_PHONE_VERIFY:
        validation_url = data.get("validation_url", "")
        task = asyncio.ensure_future(
            run_phone_verify(profile_id, validation_url, on_step=on_step, cancel_token=cancel_token)
        )
    elif action == ACTION_PAYMENTS_COUNTRY:
        task = asyncio.ensure_future(
            run_change_payments_country(
                profile_id,
                account_id,
                payment_config or {},
                password,
                totp_secret,
                target_country=(payment_config or {}).get("country", "US"),
                on_step=on_step,
                cancel_token=cancel_token,
            )
        )
    elif action == ACTION_FAMILY_SWAP:
        swap_remove = [e.strip() for e in str(data.get("remove_emails", "")).split(",") if e.strip()]
        swap_count = int(data.get("new_count", "0") or "0")
        swap_specific = [e.strip() for e in str(data.get("specific_emails", "")).split(",") if e.strip()]
        await handle_family_swap(
            ws=job,
            msg_queue=msg_queue,
            cancel_token=cancel_token,
            profile_id=profile_id,
            account_id=account_id,
            password=password,
            totp_secret=totp_secret,
            remove_emails=swap_remove,
            new_count=swap_count,
            specific_emails=swap_specific or None,
        )
        return

    if task is None:
        return

    await drain_task_queue(job, msg_queue, task, cancel_token)

    result, error_message = get_task_result(task)
    if not result:
        exc = task.exception()
        if isinstance(exc, CancelledError) or cancel_token.is_cancelled:
            await job.send_json({
                "type": "result",
                "success": False,
                "message": "操作已取消",
                "duration_ms": 0,
            })
        else:
            await job.send_json({
                "type": "result",
                "success": False,
                "message": f"操作异常: {error_message}",
                "duration_ms": 0,
            })
        return

    if result.success:
        if action == ACTION_LOGIN:
            handle_login_success(
                account_id,
                profile_id,
                email,
                password,
                totp_secret,
                recovery_email,
            )
        else:
            save_browser_cookies(account_id, profile_id)
        if action == ACTION_OAUTH and hasattr(result, "extra") and result.extra and result.extra.get("credential"):
            save_oauth_credential(account_id, result.extra["credential"])
    if action in (
        ACTION_FAMILY_CREATE,
        ACTION_FAMILY_INVITE,
        ACTION_FAMILY_ACCEPT,
        ACTION_FAMILY_REMOVE,
        ACTION_FAMILY_LEAVE,
    ):
        extra_data = {}
        if action == ACTION_FAMILY_INVITE:
            extra_data["invite_email"] = data.get("invite_email", "")
            extra_data["family_created"] = bool(getattr(result, "extra", None) and result.extra.get("family_created"))
        elif action == ACTION_FAMILY_REMOVE:
            extra_data["member_email"] = data.get("member_email", "")
        elif action == ACTION_FAMILY_ACCEPT:
            extra_data["manager_account_id"] = data.get("manager_account_id")
        if action == ACTION_FAMILY_INVITE and not result.success and extra_data.get("family_created"):
            sync_group_after_action(
                action=ACTION_FAMILY_CREATE,
                account_id=account_id,
                success=True,
                result_msg="自动创建家庭组成功",
            )
        else:
            sync_group_after_action(
                action=action,
                account_id=account_id,
                success=result.success,
                result_msg=result.message,
                extra=extra_data,
            )
    payload = {
        "type": "result",
        "success": result.success,
        "message": result.message,
        "duration_ms": 0,
    }
    result_extra = getattr(result, "extra", None)
    result_error_code = getattr(result, "error_code", None)
    if result_extra:
        payload["extra"] = result_extra
    if result_error_code is not None:
        payload["error_code"] = result_error_code.value
    await job.send_json(payload)


async def _stream_job_to_ws(
    ws: WebSocket,
    job: AutomationJob,
    *,
    send_snapshot: bool,
) -> bool:
    """把托管任务的快照与实时事件流转发到当前 WS；断连仅解绑订阅，不取消任务。"""
    snapshot, snap_seq, sub_queue = job.subscribe()
    is_real_ws = isinstance(ws, WebSocket)
    try:
        if send_snapshot:
            await ws.send_json({"type": "snapshot", **snapshot})
            if snapshot.get("status") != "running":
                return True
        else:
            for step in snapshot.get("steps") or []:
                await ws.send_json(step)
            if snapshot.get("result") is not None:
                await ws.send_json(snapshot["result"])
                return True
            if snapshot.get("status") != "running":
                return True

        while True:
            while True:
                try:
                    item = sub_queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if item is None:
                    return True
                event_seq, payload = item
                if event_seq <= snap_seq:
                    continue
                await ws.send_json(payload)
                if payload.get("type") in ("result", "error"):
                    return True

            if not is_real_ws:
                item = await sub_queue.get()
                if item is None:
                    return True
                event_seq, payload = item
                if event_seq <= snap_seq:
                    continue
                await ws.send_json(payload)
                if payload.get("type") in ("result", "error"):
                    return True
                continue

            if not job.is_running:
                await asyncio.sleep(0)
                continue

            # 前端刷新或断网只退出当前订阅循环，绝不触发 job.request_cancel()。
            try:
                raw = await asyncio.wait_for(ws.receive_text(), timeout=0.05)
            except TimeoutError:
                continue
            except (WebSocketDisconnect, RuntimeError):
                return False

            try:
                incoming = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(incoming, dict) and incoming.get("action") == "cancel":
                await job.request_cancel()
    except (WebSocketDisconnect, RuntimeError):
        return False
    finally:
        job.unsubscribe(sub_queue)


# ============================================================
# WebSocket 实时操作 endpoint
# ============================================================

# 单独创建不带 auth 依赖的 ws router (WebSocket 通过 query param 认证)
ws_router = APIRouter(tags=["自动化"])


@ws_router.websocket("/ws/automation")
async def automation_websocket(ws: WebSocket):
    """
    WebSocket 实时自动化操作

    客户端发送:
      {"action": "login", "account_id": 1}
      {"action": "family-create", "account_id": 1}
      {"action": "family-invite", "account_id": 1, "invite_email": "xxx@gmail.com"}
      {"action": "family-accept", "account_id": 1}
      {"action": "family-remove", "account_id": 1, "member_email": "xxx@gmail.com"}
      {"action": "family-leave", "account_id": 1}

    服务端实时推送:
      {"type": "step", "step": 1, "name": "打开登录页", "status": "running", ...}
      {"type": "step", "step": 1, "name": "打开登录页", "status": "ok", "message": "...", ...}
      {"type": "result", "success": true, "message": "登录成功", "duration_ms": 12345}
    """
    # 认证: 从 query param 获取 token
    token = ws.query_params.get("token", "")
    if not token:
        await ws.close(code=4001, reason="Missing token")
        return

    from deps import verify_ws_token
    if not verify_ws_token(token):
        await ws.close(code=4001, reason="Invalid token")
        return

    await ws.accept()
    logger.info("WebSocket automation client connected")

    try:
        while True:
            raw = await ws.receive_text()
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                await ws.send_json({"type": "error", "message": "Invalid JSON"})
                continue

            if not isinstance(data, dict):
                await ws.send_json({"type": "error", "message": "Invalid payload"})
                continue

            action = data.get("action", "")
            account_id = data.get("account_id")

            if not account_id:
                await ws.send_json({"type": "error", "message": "缺少 account_id"})
                continue

            if action == "subscribe":
                job = automation_job_manager.get_job(account_id, job_id=data.get("job_id"))
                if job is None:
                    await ws.send_json({"type": "noop", "account_id": account_id})
                    continue
                if not await _stream_job_to_ws(ws, job, send_snapshot=True):
                    return
                continue

            if action == "cancel":
                await automation_job_manager.cancel(account_id)
                continue

            ctx, err = _prepare_job_context(account_id, action, data)
            if err or ctx is None:
                await ws.send_json({"type": "error", "message": err or "请求参数无效"})
                continue

            op_key = str(data.get("op_key") or action)
            try:
                job = automation_job_manager.start_job(
                    account_id=account_id,
                    action=action,
                    op_key=op_key,
                    runner=lambda active_job, _action=action, _ctx=ctx: _execute_automation_job(
                        active_job, _action, _ctx
                    ),
                )
            except JobAlreadyRunningError as exc:
                existing = automation_job_manager.get_job(account_id)
                if existing is not None and existing.is_running and existing.action == action:
                    if not await _stream_job_to_ws(ws, existing, send_snapshot=True):
                        return
                    continue
                await ws.send_json({"type": "error", "message": str(exc)})
                continue

            if not await _stream_job_to_ws(ws, job, send_snapshot=False):
                return

    except WebSocketDisconnect:
        logger.info("WebSocket automation client disconnected")
    except Exception as e:
        logger.error(f"WebSocket error: {e}")
        try:
            await ws.close(code=1011)
        except Exception:
            pass
