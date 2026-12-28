"""跨运行形态的数据目录解析。

普通本地/容器部署继续使用仓库内路径；macOS 桌面客户端把可变数据放到
用户目录，避免向只读的签名 App bundle 写入配置、数据库资料或浏览器数据。
"""

from __future__ import annotations

import os
from pathlib import Path


def desktop_enabled() -> bool:
    return os.environ.get("ACCOPS_DESKTOP") == "1"


def data_dir() -> Path | None:
    """返回显式/桌面模式的用户数据根目录；旧部署模式返回 ``None``。"""
    configured = os.environ.get("ACCOPS_DATA_DIR", "").strip()
    if configured:
        return Path(configured).expanduser()
    if desktop_enabled():
        return Path.home() / "Library" / "Application Support" / "AccOps"
    return None


def runtime_dir(legacy: Path) -> Path:
    """启动配置、恢复码与更新状态所在目录。"""
    root = data_dir()
    return root if root is not None else legacy


def browser_profiles_dir(legacy: Path) -> Path:
    root = data_dir()
    return root / "browser-profiles" if root is not None else legacy


def automation_logs_dir(legacy: Path) -> Path:
    root = data_dir()
    return root / "automation-logs" if root is not None else legacy


def ensure_private_dir(path: Path) -> Path:
    """创建目录，并只对本次新建的目录收紧到当前用户可读写。"""
    if path.exists():
        return path
    missing: list[Path] = []
    cursor = path
    while not cursor.exists():
        missing.append(cursor)
        cursor = cursor.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
        try:
            directory.chmod(0o700)
        except OSError:
            # 某些文件系统不支持 POSIX 权限；不应因此阻止应用启动。
            pass
    return path
