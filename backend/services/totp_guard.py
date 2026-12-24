"""TOTP 提交去重与新鲜度保护。

Google 的一次性验证码（TOTP）在同一个 30 秒窗口内只能使用一次。登录成功后如果
立刻进入重验证（改密 / 改美区 / 家庭组），间隔往往不足 30 秒，此时直接用 pyotp
再算一次会得到与刚才完全相同的 6 位验证码，Google 会返回 "Wrong code. Try again."。

本模块记录每个 TOTP 密钥最近一次提交（占用）的验证码：
- 当前窗口验证码与上次已提交的验证码相同，或与页面上残留的旧验证码相同 → 等到下一个窗口；
- 当前验证码剩余有效期不足（默认 5 秒）→ 同样等待下一个窗口，避免提交途中跨窗失效；
- 同一密钥并发调用不会拿到同一个验证码。
"""
from __future__ import annotations

import base64
import hashlib
import re
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

import pyotp

from services.cancellation import check_active_cancel, sleep_active_cancel

TOTP_PERIOD = 30
DEFAULT_MIN_REMAINING_SECONDS = 5.0
ROLLOVER_BUFFER_SECONDS = 0.5
_STALE_RESERVATION_SECONDS = 3600.0


@dataclass(frozen=True)
class _Reservation:
    code: str
    step: int
    reserved_at: float


_lock = threading.Lock()
_reservations: dict[str, _Reservation] = {}


def normalize_totp_secret(secret: str) -> str:
    """去掉密钥中的全部空白字符，兼容导入时带空格的 Authenticator 密钥。"""
    return "".join(str(secret or "").split())


def normalize_totp_key(secret: str) -> str:
    """规范化 2FA 密钥：去掉空白和连字符并转大写（Google setup key 常见格式）。"""
    return re.sub(r"[\s-]+", "", str(secret or "")).upper()


def is_valid_totp_key(secret: str) -> bool:
    """校验 2FA 密钥是否为可解码的 Base32 字符串（长度 16~64）。"""
    key = normalize_totp_key(secret)
    if not (16 <= len(key) <= 64):
        return False
    if not re.fullmatch(r"[A-Z2-7]+", key):
        return False
    padded = key + "=" * ((-len(key)) % 8)
    try:
        base64.b32decode(padded)
    except Exception:
        return False
    return True


def _secret_key(secret: str) -> str:
    normalized = normalize_totp_secret(secret).upper()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _code_for_step(totp: pyotp.TOTP, step: int) -> str:
    return totp.at(step * TOTP_PERIOD)


def claim_totp_code(
    secret: str,
    *,
    avoid_codes: Iterable[str] = (),
    min_remaining: float = DEFAULT_MIN_REMAINING_SECONDS,
    now_fn: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
) -> str:
    """计算并占用一个可提交的 TOTP 验证码，保证与旧验证码不同。

    调用方在验证码真正提交给 Google 后无需额外操作；如果填表或点击失败
    （验证码并没有提交给 Google），应调用 release_totp_code() 归还占用，
    避免下一次无谓等待 30 秒。
    """
    normalized = normalize_totp_secret(secret)
    if not normalized:
        raise ValueError("TOTP 密钥为空")

    avoid = {str(code).strip() for code in avoid_codes if str(code).strip()}
    key = _secret_key(normalized)
    totp = pyotp.TOTP(normalized)
    clock = now_fn or time.time
    sleep = sleep_fn or sleep_active_cancel
    now = float(clock())

    while True:
        check_active_cancel()
        step = int(now // TOTP_PERIOD)
        code = _code_for_step(totp, step)
        remaining = (step + 1) * TOTP_PERIOD - now

        with _lock:
            previous = _reservations.get(key)
            if previous is not None and now - previous.reserved_at > _STALE_RESERVATION_SECONDS:
                _reservations.pop(key, None)
                previous = None
            reused = previous is not None and previous.code == code
            if not reused and code not in avoid and remaining >= min_remaining:
                _reservations[key] = _Reservation(code=code, step=step, reserved_at=now)
                return code

        # 当前验证码已用过 / 与旧码相同 / 剩余有效期不足：等待下一个 30 秒窗口
        target = (step + 1) * TOTP_PERIOD + ROLLOVER_BUFFER_SECONDS
        sleep(max(0.05, target - now))
        # 某些单测会把 clock/sleep 都 mock 掉；用逻辑时间推进保证循环必然收敛
        now = max(float(clock()), target)


def release_totp_code(secret: str, code: str) -> None:
    """归还尚未真正提交的验证码占用。"""
    if not secret or not code:
        return
    key = _secret_key(secret)
    with _lock:
        reserved = _reservations.get(key)
        if reserved is not None and reserved.code == code:
            _reservations.pop(key, None)


def reset_totp_reservations() -> None:
    """清空占用记录（测试用）。"""
    with _lock:
        _reservations.clear()
