"""读取宿主机生成的更新检测结果，只暴露经过校验的白名单字段。"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

import config

SHA_RE = re.compile(r"^[0-9a-f]{40}$")
TIMESTAMP_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
BRANCH_RE = re.compile(r"^[A-Za-z0-9._/-]+$")
MAX_STATUS_FILE_BYTES = 64 * 1024
DEFAULT_BRANCH = "main"


def _valid_sha(value: Any) -> str:
    if isinstance(value, str) and SHA_RE.fullmatch(value):
        return value
    return ""


def _valid_timestamp(value: Any) -> str:
    if isinstance(value, str) and TIMESTAMP_RE.fullmatch(value):
        return value
    return ""


def _valid_branch(value: Any) -> str:
    if isinstance(value, str) and BRANCH_RE.fullmatch(value):
        return value
    return ""


def _status_path() -> Path:
    configured = os.environ.get("ACCOPS_UPDATE_STATUS_PATH", "").strip()
    if configured:
        return Path(configured)
    return config.RUNTIME_DIR / "updater" / "update-status.json"


def _read_status_file() -> dict[str, Any] | None:
    path = _status_path()
    try:
        if not path.is_file():
            return None
        with path.open("rb") as handle:
            raw = handle.read(MAX_STATUS_FILE_BYTES + 1)
        if len(raw) > MAX_STATUS_FILE_BYTES:
            return None
        data = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def get_update_status() -> dict[str, Any]:
    """返回页面所需的更新状态；文件缺失、损坏或字段异常时安全降级为 unknown。"""

    if config.DESKTOP:
        return {
            "status": "unknown",
            "branch": DEFAULT_BRANCH,
            "deployed_sha": "",
            "latest_sha": "",
            "update_available": False,
            "checked_at": "",
            "last_attempt_at": "",
        }

    data = _read_status_file()
    valid_document = (
        data is not None
        and type(data.get("schema")) is int
        and data.get("schema") == 1
    )

    # 状态文件只会在所有服务成功启动后写入，是“完整部署到该提交”的权威记录；
    # 容器环境变量仅作为状态文件缺失时的实际运行版本兜底。
    deployed = _valid_sha(data.get("deployed_sha")) if valid_document else ""
    if not deployed:
        deployed = _valid_sha(os.environ.get("ACCOPS_DEPLOYED_SHA", ""))

    result: dict[str, Any] = {
        "status": "unknown",
        "branch": DEFAULT_BRANCH,
        "deployed_sha": deployed,
        "latest_sha": "",
        "update_available": False,
        "checked_at": "",
        "last_attempt_at": "",
    }
    if not valid_document or not deployed:
        return result

    branch = _valid_branch(data.get("branch"))
    if not branch:
        return result
    result["branch"] = branch
    if data.get("status") != "ok":
        return result

    latest = _valid_sha(data.get("latest_sha"))
    checked_at = _valid_timestamp(data.get("checked_at"))
    if not latest or not checked_at:
        return result

    last_attempt_at = _valid_timestamp(data.get("last_attempt_at")) or checked_at
    result.update(
        status="ok",
        latest_sha=latest,
        update_available=deployed != latest,
        checked_at=checked_at,
        last_attempt_at=last_attempt_at,
    )
    return result
