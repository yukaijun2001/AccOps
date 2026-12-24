"""Pytest 全局夹具。"""
import pytest

from services.totp_guard import reset_totp_reservations


@pytest.fixture(autouse=True)
def _reset_totp_reservations():
    """避免同一 TOTP 密钥在用例之间互相占用验证码（真实环境同一密钥 30 秒内只能提交一次）。"""
    reset_totp_reservations()
    yield
    reset_totp_reservations()
