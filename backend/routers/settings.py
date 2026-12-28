"""系统设置路由 — 通过 services.runtime_config 单一数据源读写。"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

import config
from deps import verify_token
from routers.environment import settings_router
from services import runtime_config

router = APIRouter(
    prefix="/settings",
    tags=["系统设置"],
    dependencies=[Depends(verify_token)],
)
router.include_router(settings_router)


class SettingsResponse(BaseModel):
    desktop: bool
    debug_mode: bool
    headless_mode: bool
    default_sms_provider_id: str
    age_verify_enabled: bool
    auto_clean_storage: bool
    card_number: str
    card_expiry: str
    card_cvv: str
    card_zip: str
    cliproxy_base_url: str
    cliproxy_api_key: str
    nocaptcha_enabled: bool
    nocaptcha_api_key: str
    max_concurrent_browsers: int
    browser_idle_timeout_minutes: int
    browser_manual_wait_minutes: int
    browser_max_rss_mb: int


class SettingsUpdateRequest(BaseModel):
    debug_mode: bool | None = None
    headless_mode: bool | None = None
    default_sms_provider_id: str | None = None
    age_verify_enabled: bool | None = None
    auto_clean_storage: bool | None = None
    card_number: str | None = None
    card_expiry: str | None = None
    card_cvv: str | None = None
    card_zip: str | None = None
    cliproxy_base_url: str | None = None
    cliproxy_api_key: str | None = None
    nocaptcha_enabled: bool | None = None
    nocaptcha_api_key: str | None = None
    # 0 表示无上限；正整数表示按需限流。不设置最大值。
    max_concurrent_browsers: int | None = Field(default=None, ge=0)
    browser_idle_timeout_minutes: int | None = Field(default=None, ge=0, le=120)
    browser_manual_wait_minutes: int | None = Field(default=None, ge=5, le=120)
    browser_max_rss_mb: int | None = Field(default=None, ge=0, le=8192)


_BOOL_KEYS = (
    "debug_mode",
    "headless_mode",
    "age_verify_enabled",
    "auto_clean_storage",
    "nocaptcha_enabled",
)
_STR_KEYS = (
    "default_sms_provider_id",
    "card_number",
    "card_expiry",
    "card_cvv",
    "card_zip",
    "cliproxy_base_url",
    "cliproxy_api_key",
    "nocaptcha_api_key",
)
_INT_KEYS = (
    "max_concurrent_browsers",
    "browser_idle_timeout_minutes",
    "browser_manual_wait_minutes",
    "browser_max_rss_mb",
)


def _build_response() -> SettingsResponse:
    return SettingsResponse(
        desktop=config.DESKTOP,
        debug_mode=runtime_config.get_bool("debug_mode"),
        headless_mode=runtime_config.get_bool("headless_mode"),
        default_sms_provider_id=runtime_config.get_str("default_sms_provider_id"),
        age_verify_enabled=runtime_config.get_bool("age_verify_enabled"),
        auto_clean_storage=runtime_config.get_bool("auto_clean_storage"),
        card_number=runtime_config.get_str("card_number"),
        card_expiry=runtime_config.get_str("card_expiry"),
        card_cvv=runtime_config.get_str("card_cvv"),
        card_zip=runtime_config.get_str("card_zip"),
        cliproxy_base_url=runtime_config.get_str("cliproxy_base_url"),
        cliproxy_api_key=runtime_config.get_str("cliproxy_api_key"),
        nocaptcha_enabled=runtime_config.get_bool("nocaptcha_enabled"),
        nocaptcha_api_key=runtime_config.get_str("nocaptcha_api_key"),
        max_concurrent_browsers=runtime_config.get_int(
            "max_concurrent_browsers", min_value=0
        ),
        browser_idle_timeout_minutes=runtime_config.get_int(
            "browser_idle_timeout_minutes", min_value=0, max_value=120
        ),
        browser_manual_wait_minutes=runtime_config.get_int(
            "browser_manual_wait_minutes", min_value=5, max_value=120
        ),
        browser_max_rss_mb=runtime_config.get_int(
            "browser_max_rss_mb", min_value=0, max_value=8192
        ),
    )


@router.get("")
def get_settings():
    """获取所有系统设置"""
    return _build_response()


@router.put("")
def update_settings(req: SettingsUpdateRequest):
    """更新系统设置"""
    payload = req.model_dump(exclude_unset=True)
    if config.DESKTOP and payload.get("headless_mode") is True:
        raise HTTPException(
            status_code=409,
            detail="桌面客户端固定使用有头 Chrome 以保持真实浏览器环境，不能启用无头模式。",
        )
    for key in _BOOL_KEYS:
        if key in payload and payload[key] is not None:
            runtime_config.set_value(key, "true" if payload[key] else "false")
    for key in _STR_KEYS:
        if key in payload and payload[key] is not None:
            runtime_config.set_value(key, payload[key])
    for key in _INT_KEYS:
        if key in payload and payload[key] is not None:
            runtime_config.set_value(key, str(int(payload[key])))
    return _build_response()
