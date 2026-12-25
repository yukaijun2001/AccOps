"""自动化共享类型与步骤追踪。"""
from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum

from services.cancellation import (
    CancellationToken,
    CancelledError,
    bind_cancel_token,
    check_active_cancel,
    get_active_cancel_token,
    interrupt_page_on_cancel,
    register_httpx_client_cancel,
    register_page_cancel_hook,
    sleep_active_cancel,
)

__all__ = [
    "AutomationResult",
    "CancellationToken",
    "CancelledError",
    "ErrorCode",
    "FamilyDiscoverResult",
    "StepLog",
    "StepTracker",
    "bind_cancel_token",
    "check_active_cancel",
    "get_active_cancel_token",
    "interrupt_page_on_cancel",
    "register_httpx_client_cancel",
    "register_page_cancel_hook",
    "sleep_active_cancel",
]

logger = logging.getLogger(__name__)


class ErrorCode(StrEnum):
    """自动化操作的标准错误码。前端可按 code 走 UI 分支，避免字符串匹配。"""
    COOKIES_EXPIRED = "cookies_expired"
    RAPT_FAILED = "rapt_failed"
    BROWSER_NOT_RUNNING = "browser_not_running"
    RPC_ERROR = "rpc_error"
    SMS_TIMEOUT = "sms_timeout"
    NO_INVITATION = "no_invitation"
    NETWORK_ERROR = "network_error"
    CANCELLED = "cancelled"
    CAPTCHA_REQUIRED = "captcha_required"
    MANUAL_VERIFICATION_REQUIRED = "manual_verification_required"
    INVALID_CREDENTIALS = "invalid_credentials"
    LOGIN_REJECTED = "login_rejected"
    ACCOUNT_ABANDONED = "account_abandoned"
    NO_GOOGLE_ONE_SUBSCRIPTION = "no_google_one_subscription"
    HOME_ADDRESS_PREFLIGHT_FAILED = "home_address_preflight_failed"


@dataclass
class StepLog:
    step_num: int
    name: str
    status: str
    message: str
    timestamp: str
    duration_ms: int = 0

    def to_dict(self):
        data = {
            "step": self.step_num,
            "name": self.name,
            "status": self.status,
            "message": self.message,
            "timestamp": self.timestamp,
        }
        if self.duration_ms:
            data["duration_ms"] = self.duration_ms
        return data


@dataclass
class AutomationResult:
    success: bool
    message: str
    step: str = ""
    steps: list = field(default_factory=list)
    duration_ms: int = 0
    extra: dict = field(default_factory=dict)
    error_code: ErrorCode | None = None
    # 仅限进程内使用，绝不由 to_dict()/WS payload 序列化（例如换绑 2FA 的新密钥）。
    private: dict = field(default_factory=dict, repr=False, compare=False)

    def to_dict(self):
        data = {
            "success": self.success,
            "message": self.message,
            "step": self.step,
            "steps": self.steps,
            "duration_ms": self.duration_ms,
        }
        if self.extra:
            data["extra"] = self.extra
        if self.error_code is not None:
            data["error_code"] = self.error_code.value
        return data


class StepTracker:
    """自动化步骤追踪器。"""

    def __init__(self, task_name: str, on_step: Callable | None = None):
        self.task_name = task_name
        self.on_step = on_step
        self.steps: list[StepLog] = []
        self._step_counter = 0
        self._start_time = time.time()
        self._step_start = 0.0

    def step(self, name: str, status: str, message: str = ""):
        self._step_counter += 1
        now = datetime.now(UTC).isoformat()
        duration = int((time.time() - self._step_start) * 1000) if self._step_start else 0
        self._step_start = time.time()

        log = StepLog(
            step_num=self._step_counter,
            name=name,
            status=status,
            message=message,
            timestamp=now,
            duration_ms=duration,
        )
        self.steps.append(log)

        icon = {"ok": "✓", "fail": "✗", "skip": "⊘", "info": "ℹ"}.get(status, "?")
        logger.info("[%s] %s Step %s: %s - %s", self.task_name, icon, self._step_counter, name, message)

        if self.on_step:
            try:
                data = log.to_dict()
                data["type"] = "step"
                data["status"] = "running" if status == "info" else status
                self.on_step(data)
            except Exception as e:
                logger.debug("[%s] on_step callback error: %s", self.task_name, e)

    def result(
        self,
        success: bool,
        message: str,
        step: str = "done",
        extra: dict | None = None,
        error_code: ErrorCode | None = None,
    ) -> AutomationResult:
        total_ms = int((time.time() - self._start_time) * 1000)
        logger.info("[%s] %s %s (%sms)", self.task_name, "[OK]" if success else "[FAIL]", message, total_ms)

        result = AutomationResult(
            success=success,
            message=message,
            step=step,
            steps=[step_log.to_dict() for step_log in self.steps],
            duration_ms=total_ms,
            extra=extra or {},
            error_code=error_code,
        )

        if self.on_step:
            try:
                payload = {
                    "type": "result",
                    "success": success,
                    "message": message,
                    "step": step,
                    "duration_ms": total_ms,
                }
                if extra:
                    payload["extra"] = extra
                if error_code is not None:
                    payload["error_code"] = error_code.value
                self.on_step(payload)
            except Exception as e:
                logger.debug("[%s] on_step result callback error: %s", self.task_name, e)

        return result


@dataclass
class FamilyDiscoverResult:
    success: bool
    has_group: bool = False
    role: str = ""
    members: list = field(default_factory=list)
    member_count: int = 0
    message: str = ""
    cookies_expired: bool = False
    subscription_status: str = ""
    subscription_expiry: str = ""
    error_code: ErrorCode | None = None
    extra: dict = field(default_factory=dict)

    def to_dict(self):
        data = {
            "success": self.success,
            "has_group": self.has_group,
            "role": self.role,
            "members": self.members,
            "member_count": self.member_count,
            "message": self.message,
            "subscription_status": self.subscription_status,
        }
        if self.cookies_expired:
            data["cookies_expired"] = True
        if self.error_code is not None:
            data["error_code"] = self.error_code.value
        if self.extra:
            data["extra"] = self.extra
        return data
