"""SQLAlchemy ORM 模型定义"""
from datetime import UTC, datetime

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    Column,
    ForeignKey,
    Index,
    Integer,
    String,
    Table,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, relationship

from core.constants import (
    DEFAULT_LANGUAGE,
    DEFAULT_OS_TYPE,
    DEFAULT_SCREEN_HEIGHT,
    DEFAULT_SCREEN_WIDTH,
    DEFAULT_SMS_COUNTRY,
)


class Base(DeclarativeBase):
    pass


# 账号 - 标签 多对多关联表
account_tags_table = Table(
    "account_tags",
    Base.metadata,
    Column("account_id", Integer, ForeignKey("accounts.id", ondelete="CASCADE"), primary_key=True),
    Column("tag_id", Integer, ForeignKey("tags.id", ondelete="CASCADE"), primary_key=True),
    Index("ix_account_tags_tag_id", "tag_id"),
)


class Config(Base):
    __tablename__ = "config"

    key = Column(String, primary_key=True)
    value = Column(Text, nullable=False)


class Group(Base):
    __tablename__ = "family_groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    main_account_id = Column(Integer, ForeignKey("accounts.id", use_alter=True), nullable=True)
    member_count = Column(Integer, default=0)  # 家庭组实际成员数 (含系统外成员)
    notes = Column(Text, default="")
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # 关系
    accounts = relationship("Account", back_populates="group", foreign_keys="Account.family_group_id")
    main_account = relationship("Account", foreign_keys=[main_account_id], post_update=True)


class Account(Base):
    __tablename__ = "accounts"
    # 与 alembic 迁移 640a8aedf3cf 同步声明, 否则 alembic check 会把 DB 中已有索引识别为待删除
    __table_args__ = (
        Index("ix_accounts_email_lower", text("lower(email)"), unique=True),
        Index("ix_accounts_family_group_id", "family_group_id"),
        Index("ix_accounts_status", "status", postgresql_where=text("status != ''")),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    email = Column(String, nullable=False)
    password = Column(Text, default="")
    password_changed_at = Column(TIMESTAMP(timezone=True), nullable=True)  # 最近一次改密成功时间
    recovery_email = Column(Text, default="")
    totp_secret = Column(Text, default="")
    totp_secret_changed_at = Column(TIMESTAMP(timezone=True), nullable=True)  # 最近一次换绑 2FA 成功时间
    family_group_id = Column(Integer, ForeignKey("family_groups.id", ondelete="SET NULL"), nullable=True)
    is_family_pending = Column(Boolean, default=False)  # 家庭组邀请待接受
    subscription_status = Column(String, default="")  # 订阅状态: free / ultra
    subscription_expiry = Column(String, default="")  # 订阅到期日, 如 "Mar 23, 2026"
    cookies_json = Column(Text, default="")  # 登录后保存的 cookies (JSON), 用于纯 HTTP 操作
    oauth_credential_json = Column(Text, default="")  # OAuth 认证 JSON (antigravity 格式)
    retired_at = Column(TIMESTAMP(timezone=True), nullable=True)  # 从家庭组退出/移除的时间
    region_code = Column(String(8), nullable=False, default="", server_default="")  # Google 地区: "" | "US" | "VN" | "NONE"(无付款资料)
    region_source = Column(String(16), nullable=False, default="", server_default="")  # 地区来源: "" | "verified"(实测) | "manual"(手动)
    region_profile_id = Column(String(64), nullable=False, default="", server_default="")  # 实测到的 Payments Profile ID
    region_verified_at = Column(TIMESTAMP(timezone=True), nullable=True)  # 地区确认时间
    recharge_status = Column(String(16), nullable=False, default="", server_default="")  # 充值支持: "" | "supported" | "unsupported" | "error"
    recharge_message = Column(String(255), nullable=False, default="", server_default="")  # 最近一次充值检测说明
    recharge_checked_at = Column(TIMESTAMP(timezone=True), nullable=True)  # 充值支持检测时间
    status = Column(String, default="")  # 账号状态: "" | "retired" | "unusable" | "abandoned"
    notes = Column(Text, default="")
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # 关系
    group = relationship("Group", back_populates="accounts", foreign_keys=[family_group_id])
    browser_profiles = relationship("BrowserProfile", back_populates="account", cascade="all, delete-orphan")
    payment_profile = relationship(
        "PaymentProfile",
        back_populates="account",
        uselist=False,
        cascade="all, delete-orphan",
    )
    tags = relationship("Tag", secondary=account_tags_table, back_populates="accounts")


class Tag(Base):
    """用户自定义标签 (账号多对多关联)"""
    __tablename__ = "tags"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False, unique=True)
    sort_order = Column(Integer, default=0, nullable=False)
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    accounts = relationship("Account", secondary=account_tags_table, back_populates="tags")


class BrowserProfile(Base):
    __tablename__ = "browser_profiles"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)

    # 代理
    proxy_type = Column(String, default="")        # http / socks5 / 空=不使用
    proxy_host = Column(String, default="")
    proxy_port = Column(Integer, nullable=True)
    proxy_username = Column(String, default="")
    proxy_password = Column(String, default="")

    # 指纹
    user_agent = Column(Text, default="")
    os_type = Column(String, default=DEFAULT_OS_TYPE)        # windows / macos / linux
    timezone = Column(String, default="")            # e.g. America/New_York
    language = Column(String, default=DEFAULT_LANGUAGE)
    screen_width = Column(Integer, default=DEFAULT_SCREEN_WIDTH)
    screen_height = Column(Integer, default=DEFAULT_SCREEN_HEIGHT)
    webrtc_disabled = Column(Boolean, default=True)

    notes = Column(Text, default="")
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))

    # 关系
    account = relationship("Account", back_populates="browser_profiles")


class PaymentProfile(Base):
    """账号的 Google Payments 账单资料与最近一次切换结果。"""

    __tablename__ = "payment_profiles"
    __table_args__ = (
        UniqueConstraint("account_id", name="uq_payment_profiles_account_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="CASCADE"), nullable=False)

    country = Column(String(2), nullable=False, default="US")
    cardholder_name = Column(String(100), nullable=False)
    address_line1 = Column(String(200), nullable=False)
    address_line2 = Column(String(200), nullable=False, default="")
    city = Column(String(100), nullable=False)
    state = Column(String(2), nullable=False)
    postal_code = Column(String(16), nullable=False)

    card_number = Column(Text, nullable=False, default="")
    card_cvc = Column(Text, nullable=False, default="")
    card_last4 = Column(String(4), nullable=False, default="")
    expiry_month = Column(Integer, nullable=False)
    expiry_year = Column(Integer, nullable=False)

    payments_profile_id = Column(String(64), nullable=False, default="")
    status = Column(String(32), nullable=False, default="configured")
    payment_method_rejected = Column(Boolean, nullable=False, default=False)
    provider_error_code = Column(String(64), nullable=False, default="")
    verified_at = Column(TIMESTAMP(timezone=True), nullable=True)
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(
        TIMESTAMP(timezone=True),
        default=lambda: datetime.now(UTC),
        onupdate=lambda: datetime.now(UTC),
    )

    account = relationship("Account", back_populates="payment_profile")


class SmsProvider(Base):
    """接码提供商配置"""
    __tablename__ = "sms_providers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String, nullable=False)  # 显示名称, 如 "HeroSMS 主号"
    provider_type = Column(String, nullable=False, default="herosms")  # herosms / smsbus
    api_key = Column(Text, default="")
    default_country = Column(Integer, default=DEFAULT_SMS_COUNTRY)  # 该提供商的默认国家
    default_service = Column(String, default="go")  # 该提供商的默认服务
    balance = Column(String, default="")  # 缓存余额
    notes = Column(Text, default="")
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))


class SmsActivation(Base):
    """接码记录"""
    __tablename__ = "sms_activations"
    __table_args__ = (
        Index("ix_sms_activations_provider_id", "provider_id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    activation_id = Column(String, nullable=False, index=True)  # HeroSMS 返回的激活 ID
    provider_id = Column(Integer, ForeignKey("sms_providers.id", ondelete="SET NULL"), nullable=True)  # 关联的提供商
    phone_number = Column(String, default="")  # 手机号码
    service = Column(String, default="")  # 服务代码, 如 "go" (Google)
    country = Column(Integer, default=0)  # 国家 ID
    country_name = Column(String, default="")  # 国家名称
    operator = Column(String, default="")  # 运营商
    cost = Column(String, default="")  # 费用
    sms_code = Column(String, default="")  # 收到的验证码
    sms_text = Column(String, default="")  # 完整短信内容
    status = Column(String, default="pending")  # pending / code_received / finished / cancelled / error
    account_id = Column(Integer, ForeignKey("accounts.id", ondelete="SET NULL"), nullable=True)  # 关联的账号
    account_email = Column(String, default="")  # 冗余存储邮箱, 方便查询
    notes = Column(Text, default="")  # 备注
    created_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC))
    updated_at = Column(TIMESTAMP(timezone=True), default=lambda: datetime.now(UTC), onupdate=lambda: datetime.now(UTC))
