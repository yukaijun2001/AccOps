"""随机密码生成与密码校验工具。

随机密码严格由大小写英文字母 (A-Z, a-z) 与数字 (0-9) 构成，
使用加密安全随机源 (secrets)，并保证包含至少 1 个大写字母、1 个小写字母和 1 个数字。
"""
from __future__ import annotations

import secrets
import string

PASSWORD_MIN_LENGTH = 8
PASSWORD_MAX_LENGTH = 64
PASSWORD_CUSTOM_MAX_LENGTH = 100
PASSWORD_DEFAULT_LENGTH = 16

UPPERCASE_CHARS = string.ascii_uppercase
LOWERCASE_CHARS = string.ascii_lowercase
DIGIT_CHARS = string.digits
ALPHANUMERIC_CHARS = UPPERCASE_CHARS + LOWERCASE_CHARS + DIGIT_CHARS
_ALPHANUMERIC_SET = frozenset(ALPHANUMERIC_CHARS)

_SYSTEM_RANDOM = secrets.SystemRandom()


def validate_password_length(length: int) -> int:
    """校验随机密码位数，返回合法整数位数。"""
    if isinstance(length, bool) or not isinstance(length, int):
        raise ValueError("密码位数必须为整数")
    if length < PASSWORD_MIN_LENGTH or length > PASSWORD_MAX_LENGTH:
        raise ValueError(f"密码位数须在 {PASSWORD_MIN_LENGTH} 到 {PASSWORD_MAX_LENGTH} 位之间")
    return length


def generate_random_password(
    length: int = PASSWORD_DEFAULT_LENGTH,
    *,
    exclude: str = "",
) -> str:
    """生成指定位数的随机密码（仅包含随机大小写字母和数字）。"""
    target_len = validate_password_length(length)

    for _ in range(16):
        chars = [
            secrets.choice(UPPERCASE_CHARS),
            secrets.choice(LOWERCASE_CHARS),
            secrets.choice(DIGIT_CHARS),
            *(secrets.choice(ALPHANUMERIC_CHARS) for _ in range(target_len - 3)),
        ]
        _SYSTEM_RANDOM.shuffle(chars)
        candidate = "".join(chars)
        if not exclude or candidate != exclude:
            return candidate

    raise RuntimeError("未能生成与当前密码不同的随机密码")


def is_alphanumeric_password(password: str) -> bool:
    """检查密码是否全部由 ASCII 大小写字母和数字组成。"""
    return bool(password) and all(ch in _ALPHANUMERIC_SET for ch in password)


def validate_new_password(password: str, *, current_password: str = "") -> str:
    """校验目标新密码是否满足 Google 改密基本约束。"""
    if not isinstance(password, str) or not password:
        raise ValueError("新密码不能为空")
    if password != password.strip():
        raise ValueError("新密码首尾不能包含空格")
    if len(password) < PASSWORD_MIN_LENGTH:
        raise ValueError(f"新密码至少需要 {PASSWORD_MIN_LENGTH} 位字符")
    if len(password) > PASSWORD_CUSTOM_MAX_LENGTH:
        raise ValueError(f"新密码长度不能超过 {PASSWORD_CUSTOM_MAX_LENGTH} 位")
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in password):
        raise ValueError("新密码仅支持可见 ASCII 字符")
    if current_password and password == current_password:
        raise ValueError("新密码不能与当前密码相同")
    return password


def resolve_target_password(
    mode: str,
    *,
    length: int = PASSWORD_DEFAULT_LENGTH,
    new_password: str = "",
    current_password: str = "",
) -> str:
    """根据模式解析本次改密的目标新密码。

    mode:
      - "random_each": 始终生成新的随机密码（与 current_password 去重）
      - "random_shared": 若传入 new_password 则按新密码校验使用，否则按 length 生成
      - "custom": 必须传入 new_password 并通过校验
    """
    normalized = (mode or "random_each").strip().lower()
    if normalized == "random_each":
        return generate_random_password(length, exclude=current_password)
    if normalized == "random_shared":
        if new_password:
            return validate_new_password(new_password, current_password=current_password)
        return generate_random_password(length, exclude=current_password)
    if normalized == "custom":
        return validate_new_password(new_password, current_password=current_password)
    raise ValueError(f"不支持的改密模式: {mode}")
