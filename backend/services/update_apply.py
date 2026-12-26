"""前端触发的安全更新：写入宿主机请求并读取执行进度。"""

from __future__ import annotations

import json
import os
import re
import secrets
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import config
from services.update_status import get_update_status

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
REQUEST_ID_RE = re.compile(r"^[0-9a-f]{32}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MAX_JSON_BYTES = 64 * 1024
MAX_MESSAGE_LENGTH = 300

OPERATION_STATUSES = frozenset({"queued", "running", "completed", "failed"})
ACTIVE_STATUSES = frozenset({"queued", "running"})
OPERATION_PHASES = frozenset({"waiting", "applying", "completed", "failed"})

_request_lock = threading.Lock()


class UpdateNotAvailableError(RuntimeError):
    """当前没有可应用的更新。"""


class UpdateRequestError(RuntimeError):
    """无法将更新请求交给宿主机执行。"""


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _request_path() -> Path:
    configured = os.environ.get("ACCOPS_UPDATE_REQUEST_PATH", "").strip()
    if configured:
        return Path(configured)
    return config.RUNTIME_DIR / "update-requests" / "apply-request.json"


def _operation_path() -> Path:
    configured = os.environ.get("ACCOPS_UPDATE_OPERATION_PATH", "").strip()
    if configured:
        return Path(configured)
    status_path = os.environ.get("ACCOPS_UPDATE_STATUS_PATH", "").strip()
    if status_path:
        return Path(status_path).with_name("update-operation.json")
    return config.RUNTIME_DIR / "updater" / "update-operation.json"


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_JSON_BYTES + 1)
        if len(raw) > MAX_JSON_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _valid_sha(value: Any) -> str:
    return value if isinstance(value, str) and SHA_RE.fullmatch(value) else ""


def _valid_request_id(value: Any) -> str:
    return value if isinstance(value, str) and REQUEST_ID_RE.fullmatch(value) else ""


def _valid_timestamp(value: Any) -> str:
    return value if isinstance(value, str) and TIMESTAMP_RE.fullmatch(value) else ""


def _valid_message(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join(value.split())[:MAX_MESSAGE_LENGTH]


def _read_request() -> dict[str, str] | None:
    data = _read_json(_request_path())
    if data is None or data.get("schema") != 1:
        return None
    request_id = _valid_request_id(data.get("request_id"))
    target_sha = _valid_sha(data.get("target_sha"))
    requested_at = _valid_timestamp(data.get("requested_at"))
    if not request_id or not target_sha or not requested_at:
        return None
    return {
        "request_id": request_id,
        "target_sha": target_sha,
        "requested_at": requested_at,
    }


def _read_operation() -> dict[str, str] | None:
    data = _read_json(_operation_path())
    if data is None or data.get("schema") != 1:
        return None
    request_id = _valid_request_id(data.get("request_id"))
    status = data.get("status")
    phase = data.get("phase")
    target_sha = _valid_sha(data.get("target_sha"))
    deployed_sha = _valid_sha(data.get("deployed_sha"))
    updated_at = _valid_timestamp(data.get("updated_at"))
    if (
        not request_id
        or status not in OPERATION_STATUSES
        or phase not in OPERATION_PHASES
        or not target_sha
        or not updated_at
    ):
        return None
    return {
        "request_id": request_id,
        "status": str(status),
        "phase": str(phase),
        "target_sha": target_sha,
        "deployed_sha": deployed_sha,
        "message": _valid_message(data.get("message")),
        "updated_at": updated_at,
    }


def _idle_operation() -> dict[str, Any]:
    return {
        "active": False,
        "status": "idle",
        "phase": "idle",
        "request_id": "",
        "target_sha": "",
        "deployed_sha": "",
        "message": "",
        "updated_at": "",
    }


def _queued_operation(
    request: dict[str, str],
    deployed_sha: str = "",
) -> dict[str, Any]:
    return {
        "active": True,
        "status": "queued",
        "phase": "waiting",
        "request_id": request["request_id"],
        "target_sha": request["target_sha"],
        "deployed_sha": deployed_sha,
        "message": "更新请求已提交，等待宿主机执行",
        "updated_at": request["requested_at"],
    }


def _operation_response(operation: dict[str, str]) -> dict[str, Any]:
    return {
        "active": operation["status"] in ACTIVE_STATUSES,
        **operation,
    }


def get_update_operation(request_id: str = "") -> dict[str, Any]:
    """读取更新进度；指定 request_id 时只返回该次操作。"""

    normalized_request_id = _valid_request_id(request_id.strip())
    operation = _read_operation()
    pending = _read_request()

    if request_id.strip():
        if operation and operation["request_id"] == normalized_request_id:
            return _operation_response(operation)
        if pending and pending["request_id"] == normalized_request_id:
            return _queued_operation(pending)
        return _idle_operation()

    if operation and operation["status"] in ACTIVE_STATUSES:
        return _operation_response(operation)
    if pending:
        return _queued_operation(pending)
    return _idle_operation()


def request_update() -> dict[str, Any]:
    """生成一次安全更新请求，交由宿主机 LaunchAgent 异步执行。"""

    with _request_lock:
        current = get_update_operation()
        if current["active"]:
            return current

        status = get_update_status()
        if not status["update_available"] or not _valid_sha(status.get("latest_sha")):
            raise UpdateNotAvailableError("当前已是最新版本，无需更新")

        request = {
            "schema": 1,
            "request_id": secrets.token_hex(16),
            "target_sha": status["latest_sha"],
            "requested_at": _utc_now(),
        }
        path = _request_path()
        temp_path: Path | None = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=path.parent,
                prefix=".apply-request.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                json.dump(request, handle, ensure_ascii=False, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o644)
            os.replace(temp_path, path)
        except OSError as exc:
            raise UpdateRequestError("无法写入更新请求，请检查宿主机更新服务配置") from exc
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)

        return _queued_operation(
            {
                "request_id": request["request_id"],
                "target_sha": request["target_sha"],
                "requested_at": request["requested_at"],
            },
            status["deployed_sha"],
        )
