"""Pydantic 请求/响应模型 (Schemas)"""

import re
from datetime import date
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

TAG_NAME_MAX_LENGTH = 32


# ---- 认证 ----

class LoginRequest(BaseModel):
    password: str


class SetPasswordRequest(BaseModel):
    password: str
    confirm_password: str


class TokenResponse(BaseModel):
    access_token: str
    token_type: str


# ---- 账号 ----

class AccountBase(BaseModel):
    email: str
    password: str | None = ""
    recovery_email: str | None = ""
    totp_secret: str | None = ""
    group_id: int | None = None
    notes: str | None = ""
    tag_ids: list[int] | None = None
    region_code: str | None = None


class AccountCreate(AccountBase):
    pass


class AccountUpdate(AccountBase):
    pass


AccountStatusValue = Literal["", "unusable", "retired", "abandoned"]


class AccountStatusUpdate(BaseModel):
    """手动设置账号状态：空字符串表示恢复正常。"""

    status: AccountStatusValue = ""


class AccountImportRequest(BaseModel):
    """批量导入账号请求

    格式: 邮箱----密码----辅助邮箱----2FA密钥----短信验证链接(可选)
    每行一个账号, 用 ---- 分隔字段
    """
    text: str
    notes: str | None = ""


# ---- 标签 ----

class TagBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=TAG_NAME_MAX_LENGTH)


class TagCreate(TagBase):
    pass


class TagUpdate(TagBase):
    pass


class TagOut(BaseModel):
    id: int
    name: str
    sort_order: int = 0
    accounts_count: int = 0
    created_at: str | None = None
    updated_at: str | None = None


class TagListOut(BaseModel):
    tags: list[TagOut]


class TagCreateOut(BaseModel):
    id: int
    message: str


class MessageOut(BaseModel):
    message: str


# ---- 分组 ----

class GroupCreate(BaseModel):
    name: str
    notes: str | None = ""


class GroupUpdate(BaseModel):
    name: str
    main_account_id: int | None = None
    notes: str | None = ""


# ---- 浏览器配置 ----

class BrowserProfileBase(BaseModel):
    name: str
    account_id: int | None = None
    proxy_type: str | None = ""
    proxy_host: str | None = ""
    proxy_port: int | None = None
    proxy_username: str | None = ""
    proxy_password: str | None = ""
    user_agent: str | None = ""
    os_type: str | None = "macos"
    timezone: str | None = ""
    language: str | None = "en-US"
    screen_width: int | None = 1920
    screen_height: int | None = 1080
    webrtc_disabled: bool | None = True
    notes: str | None = ""


class BrowserProfileCreate(BrowserProfileBase):
    pass


class BrowserProfileUpdate(BrowserProfileBase):
    pass


class GuideFormSubmitRequest(BaseModel):
    """人工补填表单提交；值只在当前请求内使用，不落库、不回显。"""

    model_config = ConfigDict(extra="forbid")

    step_key: str = Field(min_length=1, max_length=128)
    values: dict[str, str] = Field(min_length=1, max_length=20)
    submit: bool = True

    @field_validator("values")
    @classmethod
    def validate_values(cls, values: dict[str, str]) -> dict[str, str]:
        for key, value in values.items():
            if not isinstance(key, str) or not key or len(key) > 32:
                raise ValueError("字段标识格式不正确")
            if not isinstance(value, str) or len(value) > 4096:
                raise ValueError("字段内容格式不正确")
        return values


# ---- Google Payments 配置 ----

def _passes_luhn(number: str) -> bool:
    """校验银行卡号校验位。"""
    total = 0
    parity = len(number) % 2
    for index, char in enumerate(number):
        digit = int(char)
        if index % 2 == parity:
            digit *= 2
            if digit > 9:
                digit -= 9
        total += digit
    return total % 10 == 0


class PaymentProfileUpdate(BaseModel):
    """PUT 付款资料。

    卡号、有效期与 CVC 必填（已存在的账号可省略 card_number / card_cvc 以沿用旧值）；
    其余账单字段留空时由服务端填充项目默认的美国资料。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    country: str = "US"
    cardholder_name: str = Field(default="", max_length=100)
    address_line1: str = Field(default="", max_length=200)
    address_line2: str = Field(default="", max_length=200)
    city: str = Field(default="", max_length=100)
    state: str = Field(default="", max_length=2)
    postal_code: str = Field(default="", max_length=10)
    card_number: str | None = Field(default=None)
    card_cvc: str | None = Field(default=None)
    expiry_month: int = Field(ge=1, le=12)
    expiry_year: int = Field(ge=2000, le=2100)

    @field_validator("expiry_year", mode="before")
    @classmethod
    def normalize_expiry_year(cls, value):
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if re.fullmatch(r"\d{2}", stripped):
                return 2000 + int(stripped)
            return stripped
        if isinstance(value, int) and 0 <= value <= 99:
            return 2000 + value
        return value

    @field_validator("country")
    @classmethod
    def validate_country(cls, value: str) -> str:
        value = value.upper()
        if value != "US":
            raise ValueError("当前仅支持美国（US）账单地址")
        return value

    @field_validator("state")
    @classmethod
    def validate_state(cls, value: str) -> str:
        value = value.upper()
        if not value:
            return value
        if not re.fullmatch(r"[A-Z]{2}", value):
            raise ValueError("州必须为两位英文字母代码")
        return value

    @field_validator("postal_code")
    @classmethod
    def validate_postal_code(cls, value: str) -> str:
        if not value:
            return value
        if not re.fullmatch(r"\d{5}(?:-\d{4})?", value):
            raise ValueError("美国邮编应为 5 位数字，或 ZIP+4 格式")
        return value

    @field_validator("card_number")
    @classmethod
    def validate_card_number(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        digits = re.sub(r"[\s-]", "", value)
        if not digits.isdigit() or not 13 <= len(digits) <= 19:
            raise ValueError("卡号应为 13 至 19 位数字")
        if not _passes_luhn(digits):
            raise ValueError("卡号未通过 Luhn 校验")
        return digits

    @field_validator("card_cvc")
    @classmethod
    def validate_card_cvc(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        if not re.fullmatch(r"\d{3,4}", value):
            raise ValueError("CVC 应为 3 或 4 位数字")
        return value

    @model_validator(mode="after")
    def validate_not_expired(self):
        today = date.today()
        if (self.expiry_year, self.expiry_month) < (today.year, today.month):
            raise ValueError("银行卡已过期")
        return self
