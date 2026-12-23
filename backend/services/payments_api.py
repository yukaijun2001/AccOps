"""Google Payments 国家/地区切换协议层。

浏览器只负责登录、密码重验证和生成 Google 的一次性页面凭据；本模块负责
构造 / 解析协议载荷、重放被浏览器捕获的请求，并以 Settings 的最终地区作为
权威结果。
"""
from __future__ import annotations

import html
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from services.cancellation import (
    CancelledError,
    check_active_cancel,
    register_httpx_client_cancel,
)

PAYMENTS_BASE_URL = "https://payments.google.com"
PAYMENTS_SETTINGS_PATH = "/gp/w/home/settings"
SAVE_INSTRUMENT_URL_PATTERN = "/instrument_manager_save_page"
WIPEOUT_SUBMIT_URL_PATTERN = "/wipeout/submit"
WIPEOUT_REASON = "WIPEOUT_REASON_DECLINE_TO_STATE"

# 仅向 payments.google.com 注入 .google.com 顶域登录态 Cookie，
# 避免携带其他子域（如 myaccount.google.com）的 host-only Cookie 触发 CookieMismatch。
GOOGLE_DOMAIN_COOKIES = frozenset({
    "SID",
    "HSID",
    "SSID",
    "APISID",
    "SAPISID",
    "__Secure-1PSID",
    "__Secure-3PSID",
    "__Secure-1PAPISID",
    "__Secure-3PAPISID",
    "__Secure-1PSIDTS",
    "__Secure-3PSIDTS",
    "__Secure-1PSIDCC",
    "__Secure-3PSIDCC",
    "SIDCC",
    "NID",
    "AEC",
    "SEARCH_SAMESITE",
    "SOCS",
})
_REQUIRED_GOOGLE_AUTH_COOKIES = frozenset({"SID", "__Secure-1PSID", "__Secure-3PSID"})
_RAW_PROFILE_ID_RE = re.compile(r"^\d{12}$|^\d{4}-\d{4}-\d{4}$")
_ISO2_RE = re.compile(r"^[A-Z]{2}$")
_AF_CALLBACK_RE = re.compile(
    r"AF_initDataCallback\(\{key:\s*'([^']+)'[^}]*?data:(.*?),\s*sideChannel:",
    re.S,
)


class PaymentsProtocolError(RuntimeError):
    """Payments 协议请求失败。"""


class PaymentsAuthError(PaymentsProtocolError):
    """Google 登录态失效或 Payments 重验证未完成。"""


class PaymentsPageStateError(PaymentsProtocolError):
    """当前 Payments iframe 缺少协议所需的动态上下文。"""


@dataclass
class PaymentsFrameState:
    """从 Payments iframe DOM 提取的动态上下文。"""

    response_context: list[Any] = field(default_factory=list)
    xsrf: str = ""
    data_tokens: dict[str, str] = field(default_factory=dict)
    session_data: str = ""

    @property
    def response_context_token(self) -> str:
        if len(self.response_context) > 1 and isinstance(self.response_context[1], str):
            return self.response_context[1]
        raise PaymentsPageStateError("Payments 页面缺少 data-response-context[1]")

    @property
    def instrument_context_token(self) -> str:
        """绑卡请求优先使用实时 data-session-data；它会随响应更新。"""
        return self.session_data or self.response_context_token


@dataclass(frozen=True)
class CapturedRequest:
    """浏览器页面生成、交由 httpx 重放的请求。"""

    url: str
    method: str = "POST"
    body: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_raw(cls, raw: dict[str, Any]) -> CapturedRequest:
        url = str(raw.get("url") or "")
        if not url:
            raise PaymentsProtocolError("捕获到的 Payments 请求缺少 URL")
        method = str(raw.get("method") or "POST").upper()
        body = raw.get("body")
        if isinstance(body, bytes):
            body = body.decode("utf-8", errors="replace")
        return cls(
            url=url,
            method=method,
            body="" if body is None else str(body),
            headers={str(k): str(v) for k, v in (raw.get("headers") or {}).items()},
        )


@dataclass(frozen=True)
class SaveInstrumentResult:
    accepted: bool
    payment_method_rejected: bool
    provider_error_code: str
    message: str


@dataclass(frozen=True)
class PaymentsSettingsSnapshot:
    country_code: str = ""
    country_name: str = ""
    profile_id: str = ""
    raw_text: str = ""

    @property
    def has_profile(self) -> bool:
        return bool(self.country_code or self.profile_id)


@dataclass(frozen=True)
class PaymentsRegionProbeResult:
    """纯 HTTP 探测 Google Payments 国家/地区的结果。"""

    status: Literal["detected", "no_profile", "auth_expired", "error"]
    country_code: str = ""
    country_name: str = ""
    profile_id: str = ""
    reauth_required: bool = False
    message: str = ""


class _PaymentsAttrsParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.contexts: list[str] = []
        self.xsrf = ""
        self.data_tokens: dict[str, str] = {}
        self.session_data = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {key: value or "" for key, value in attrs}
        if values.get("data-response-context"):
            self.contexts.append(values["data-response-context"])
        if values.get("data-session-data"):
            self.session_data = values["data-session-data"]
        if tag == "input" and values.get("name") == "xsrf" and values.get("value"):
            self.xsrf = values["value"]
        token = values.get("data-data-token")
        if token:
            key = (
                values.get("id")
                or values.get("data-id")
                or values.get("data-form-id")
                or values.get("data-parent-form-id")
            )
            if key:
                self.data_tokens[key] = token


def parse_payments_frame_state(page_html: str) -> PaymentsFrameState:
    """解析 iframe HTML 中的 response context、xsrf 与 data token。"""
    parser = _PaymentsAttrsParser()
    parser.feed(page_html or "")
    context: list[Any] = []
    for raw in parser.contexts:
        try:
            candidate = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(candidate, list) and len(candidate) > 1 and isinstance(candidate[1], str):
            context = candidate
            break
    if not context:
        raise PaymentsPageStateError("Payments iframe 缺少有效的 data-response-context")
    return PaymentsFrameState(
        response_context=context,
        xsrf=parser.xsrf,
        data_tokens=parser.data_tokens,
        session_data=parser.session_data,
    )


def build_close_payload(state: PaymentsFrameState) -> dict[str, str]:
    """构造关闭旧 Payments profile 的表单字段。

    线上执行优先重放浏览器捕获的完整请求；本函数提供可单测、可恢复的协议
    构造器，字段结构来自真实 wipeout 请求。
    """
    if not state.xsrf:
        raise PaymentsPageStateError("wipeout iframe 缺少 xsrf")
    form_token = state.data_tokens.get("confirmationForm-1", "CCg=")
    msg = [
        [None, state.response_context_token, None, [], None, None, "en-US", 1],
        [
            None,
            [
                [
                    "confirmationForm-1",
                    form_token,
                    [
                        [None, []],
                        [None, []],
                        [None, []],
                        [None, []],
                        [None, []],
                        [
                            None,
                            [
                                [
                                    "closureReasonSelector",
                                    WIPEOUT_REASON,
                                    None,
                                    None,
                                    None,
                                    None,
                                    None,
                                    None,
                                    3009,
                                ]
                            ],
                        ],
                        [None, []],
                    ],
                    None,
                    2006,
                ]
            ],
        ],
    ]
    return {
        "xsrf": state.xsrf,
        "msg": json.dumps(msg, ensure_ascii=False, separators=(",", ":")),
    }


def _address_lines(config: dict[str, Any]) -> list[str]:
    lines = [str(config.get("address_line1") or "").strip()]
    line2 = str(config.get("address_line2") or "").strip()
    if line2:
        lines.append(line2)
    return [line for line in lines if line]


def build_instrument_payload(
    state: PaymentsFrameState,
    config: dict[str, Any],
    *,
    widget_token: str,
    secure_data_token: str = "",
    telemetry: str = "",
) -> dict[str, str]:
    """构造银行卡 + 美国账单地址保存请求。

    动态 BotGuard widget token / 安全字段 token 由 iframe 生成。线上优先使用
    XHR 捕获的完整 body；这里用于协议恢复、单测和捕获失败时的降级。
    """
    if not state.xsrf:
        raise PaymentsPageStateError("instrument_manager iframe 缺少 xsrf")
    if not widget_token.startswith("!"):
        raise PaymentsPageStateError("缺少动态 BotGuard widget token")

    card_number = re.sub(r"[\s-]", "", str(config.get("card_number") or ""))
    card_cvc = str(config.get("card_cvc") or "").strip()
    if not card_number or not card_cvc:
        raise PaymentsPageStateError("付款配置缺少卡号或 CVC")

    month = int(config["expiry_month"])
    year = int(config["expiry_year"])
    country = str(config.get("country") or "US").upper()
    state_code = str(config.get("state") or "").upper()
    cardholder = str(config.get("cardholder_name") or "").strip()
    secure_data = secure_data_token or state.data_tokens.get("creditCardForm-1", "")

    msg = [
        [
            None,
            state.instrument_context_token,
            None,
            [None, [None, None, None, [widget_token]]],
            None,
            None,
            "en-US",
            1,
            1,
        ],
        None,
        None,
        [
            None,
            [
                [
                    "__secure_field__4fa1d0a7",
                    "__secure_field__4fa1d0a7",
                    month,
                    year,
                    None,
                    card_number[-4:],
                    None,
                    "__s7e_data__61bb463a",
                    cardholder,
                    [
                        [
                            country,
                            None,
                            state_code,
                            None,
                            str(config.get("city") or ""),
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            str(config.get("postal_code") or ""),
                            None,
                            _address_lines(config),
                        ],
                        None,
                        None,
                        None,
                        "billingAddress",
                        None,
                        None,
                        2001,
                    ],
                    secure_data,
                    f"0.buyertos/{country}/6/22/en,0.privacynotice/ZZ/5/12/en-GB",
                    "creditCardForm-1",
                ]
            ],
        ],
    ]
    fields = {
        "xsrf": state.xsrf,
        "3.1.0.0": card_number,
        "3.1.0.1": card_cvc,
        "msg": json.dumps(msg, ensure_ascii=False, separators=(",", ":")),
    }
    if telemetry:
        fields["kt"] = telemetry
    return fields


def _captured_form_fields(captured_body: str) -> dict[str, str]:
    """把浏览器生成的表单请求体还原为字段表，保留未知的兼容字段。"""
    return dict(parse_qsl(captured_body or "", keep_blank_values=True))


def rebuild_close_payload(
    captured_body: str,
    state: PaymentsFrameState,
) -> dict[str, str]:
    """使用协议层上下文重建关闭 Profile 的实际提交字段。

    浏览器捕获内容只用于提供点击生成的签名 URL、请求头以及可能新增的兼容字段；
    ``xsrf`` 与 ``msg`` 始终根据当前 iframe 状态重新生成。
    """
    fields = _captured_form_fields(captured_body)
    fields.update(build_close_payload(state))
    return fields


def _extract_postal_address(address_form: Any) -> list[Any] | None:
    """从 Google Payments AddressFormValue 提取 PostalAddress 列表。

    真实 Google Payments 协议（billing.pcilms `rO` field 10 -> `AddressFormValue`）为：
        card_form[9] = [PostalAddress, phone, ..., "billingAddress", ..., 2001]
        其中 PostalAddress 位于 card_form[9][0]（首元素为 2 位国家码 str 或 None）。
    同时兼容旧测试/历史多包一层数组的结构：
        card_form[9] = [[PostalAddress, ..., "billingAddress", ..., 2001]]。
    """
    if not isinstance(address_form, list) or not address_form:
        return None
    first = address_form[0]
    if not isinstance(first, list):
        return None
    if first and isinstance(first[0], list):
        inner = first[0]
        if not inner or not isinstance(inner[0], list):
            return inner
        return None
    return first


def _apply_postal_address(
    address_entry: list[Any],
    config: dict[str, Any],
    *,
    country: str,
    state_code: str,
) -> None:
    """把服务端配置的账单地址写入 PostalAddress jspb 列表，保留其余动态字段。"""
    if len(address_entry) < 14:
        address_entry.extend([None] * (14 - len(address_entry)))
    address_entry[0] = country
    address_entry[2] = state_code
    address_entry[4] = str(config.get("city") or "").strip()
    address_entry[11] = str(config.get("postal_code") or "").strip()
    address_entry[13] = _address_lines(config)


def _locate_instrument_card_form(
    msg: Any,
) -> tuple[list[Any], str, list[Any] | None]:
    """定位 InstrumentManagerSavePageValue (msg[3]) 中的 CreditCardFormValue。

    兼容 Google Payments 两种真实形态：
    1. 独立绑卡表单（InstrumentFormValue）：msg[3][1][0]，安全字段前缀 "3.1.0"
    2. 客户资料表单（CustomerFormValue）：msg[3][0][0][0]，安全字段前缀 "3.0.0.0"
    """
    if not isinstance(msg, list) or len(msg) <= 3 or not isinstance(msg[3], list):
        raise PaymentsPageStateError("捕获的绑卡请求结构不完整，无法复用动态令牌")
    page_value = msg[3]
    if len(page_value) > 1 and isinstance(page_value[1], list) and page_value[1]:
        card_form = page_value[1][0]
        if isinstance(card_form, list):
            return card_form, "3.1.0", None
    if page_value and isinstance(page_value[0], list) and page_value[0]:
        customer_form = page_value[0]
        if isinstance(customer_form[0], list) and customer_form[0]:
            card_form = customer_form[0][0]
            if isinstance(card_form, list):
                return card_form, "3.0.0.0", customer_form
    raise PaymentsPageStateError("捕获的绑卡请求结构不完整，无法复用动态令牌")


def _normalize_legal_doc_data(existing: Any, country: str) -> str:
    """优先保留浏览器生成的实时法律条款版本，仅在国家不匹配或缺失时修正。"""
    if isinstance(existing, str) and existing.strip():
        if f"/{country}/" in existing:
            return existing
        if "0.buyertos/" in existing:
            return re.sub(
                r"(0\.buyertos/)[A-Za-z]{2}(/)",
                rf"\g<1>{country}\2",
                existing,
            )
        return existing
    return f"0.buyertos/{country}/6/22/en,0.privacynotice/ZZ/5/12/en-GB"


def describe_captured_instrument_structure(captured_body: str) -> str:
    """返回脱敏后的绑卡请求结构摘要（仅字段名、类型与长度，绝不输出敏感值）。"""
    fields = _captured_form_fields(captured_body)
    keys = sorted(fields.keys())

    def _shape(value: Any, depth: int = 0) -> str:
        if value is None:
            return "null"
        if isinstance(value, bool):
            return "bool"
        if isinstance(value, (int, float)):
            return "num"
        if isinstance(value, str):
            return f"str({len(value)})"
        if isinstance(value, list):
            if depth >= 4:
                return f"list({len(value)})"
            preview = ",".join(_shape(item, depth + 1) for item in value[:16])
            suffix = ",..." if len(value) > 16 else ""
            return f"list({len(value)})[{preview}{suffix}]"
        if isinstance(value, dict):
            return f"dict({len(value)})"
        return type(value).__name__

    raw_msg = fields.get("msg", "")
    if not raw_msg:
        return f"keys={keys}, msg=missing"
    try:
        parsed = json.loads(raw_msg)
    except (TypeError, ValueError):
        return f"keys={keys}, msg=invalid_json(len={len(raw_msg)})"
    return f"keys={keys}, msg={_shape(parsed)}"


def rebuild_instrument_payload(
    captured_body: str,
    config: dict[str, Any],
) -> dict[str, str]:
    """使用协议层业务数据重建绑卡请求，仅复用浏览器生成的动态令牌。

    BotGuard widget token、secure field token、response/session context 等
    动态字段必须由 Payments iframe 生成；卡号、CVC、有效期与账单地址则始终
    来自服务端保存的配置，不能被浏览器 DOM 内容替代。
    """
    fields = _captured_form_fields(captured_body)
    raw_msg = fields.get("msg", "")
    if not raw_msg:
        raise PaymentsPageStateError("捕获的绑卡请求缺少 msg 动态上下文")
    try:
        msg = json.loads(raw_msg)
    except (TypeError, ValueError) as exc:
        raise PaymentsPageStateError("捕获的绑卡请求 msg 不是有效 JSON") from exc

    try:
        widget_token = msg[0][3][1][3][0]
    except (IndexError, KeyError, TypeError) as exc:
        raise PaymentsPageStateError("捕获的绑卡请求结构不完整，无法复用动态令牌") from exc
    if not isinstance(widget_token, str) or not widget_token.startswith("!"):
        raise PaymentsPageStateError("捕获的绑卡请求缺少有效的 BotGuard widget token")

    card_form, secure_prefix, customer_form = _locate_instrument_card_form(msg)
    if not isinstance(card_form, list) or len(card_form) < 13:
        raise PaymentsPageStateError("捕获的绑卡请求缺少 creditCardForm 字段")
    address_entry = _extract_postal_address(card_form[9])
    if address_entry is None:
        raise PaymentsPageStateError("捕获的绑卡请求缺少账单地址结构")

    card_number = re.sub(r"[\s-]", "", str(config.get("card_number") or ""))
    card_cvc = str(config.get("card_cvc") or "").strip()
    if not card_number or not card_cvc:
        raise PaymentsPageStateError("付款配置缺少卡号或 CVC")
    try:
        month = int(config["expiry_month"])
        year = int(config["expiry_year"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PaymentsPageStateError("付款配置缺少有效的卡片有效期") from exc

    country = str(config.get("country") or "US").upper()
    state_code = str(config.get("state") or "").upper()
    cardholder = str(config.get("cardholder_name") or "").strip()

    card_form[2] = month
    card_form[3] = year
    card_form[5] = card_number[-4:]
    card_form[8] = cardholder
    _apply_postal_address(address_entry, config, country=country, state_code=state_code)
    card_form[11] = _normalize_legal_doc_data(card_form[11], country)

    if customer_form is not None:
        if len(customer_form) > 3:
            legal_address = _extract_postal_address(customer_form[3])
            if legal_address is not None:
                _apply_postal_address(
                    legal_address, config, country=country, state_code=state_code
                )
        if len(customer_form) > 4 and isinstance(customer_form[4], str):
            customer_form[4] = country

    fields[f"{secure_prefix}.0"] = card_number
    fields[f"{secure_prefix}.1"] = card_cvc
    fields["msg"] = json.dumps(msg, ensure_ascii=False, separators=(",", ":"))
    return fields


def parse_save_response(response_text: str) -> SaveInstrumentResult:
    """解析 instrument_manager_save_page 响应并识别发卡行拒绝。"""
    raw = response_text or ""
    cleaned = raw
    if cleaned.startswith(")]}'"):
        cleaned = cleaned[4:].lstrip()
    start = cleaned.find("[")
    if start > 0:
        cleaned = cleaned[start:]

    strings: list[str] = []
    try:
        decoded = json.loads(cleaned)
    except json.JSONDecodeError:
        decoded = None

    def collect(value: Any) -> None:
        if isinstance(value, str):
            strings.append(value)
        elif isinstance(value, list):
            for item in value:
                collect(item)
        elif isinstance(value, dict):
            for item in value.values():
                collect(item)

    if decoded is not None:
        collect(decoded)
    else:
        strings.extend(re.findall(r'"((?:\\.|[^"\\])*)"', raw))

    combined = html.unescape(" ".join(strings) or raw)
    combined = re.sub(r"<[^>]+>", " ", combined)
    combined = re.sub(r"\s+", " ", combined).strip()
    code_match = re.search(r"\b(?:OR|GE|BV)-[A-Z0-9-]{3,}\b", combined)
    code = code_match.group(0) if code_match else ""
    lower = combined.casefold()
    issuer_declined = (
        code.startswith("OR-CCSEH-")
        or "issuer declined" in lower
        or "payment method" in lower
        or "发卡行拒绝" in combined
        or "发卡机构拒绝" in combined
    )
    has_error = bool(code) or any(
        marker in lower
        for marker in (
            "declined",
            "invalid",
            "couldn't",
            "could not",
            "try again",
            "error",
            "rejected",
            "rejected",
        )
    )
    return SaveInstrumentResult(
        accepted=not has_error,
        payment_method_rejected=issuer_declined,
        provider_error_code=code,
        message=combined[:1000],
    )


def parse_settings_text(visible_text: str) -> PaymentsSettingsSnapshot:
    """从 Settings 的可见文本提取权威国家/地区与 profile ID。"""
    text = re.sub(r"\s+", " ", visible_text or "").strip()
    country_code = ""
    country_name = ""
    match = re.search(
        r"Country/Region\s+(.{1,80}?)\s*\(([A-Z]{2})\)",
        text,
        flags=re.IGNORECASE,
    )
    if match:
        country_name = match.group(1).strip(" :-")
        country_code = match.group(2).upper()

    if not country_code:
        fallback = re.search(r"\bUnited States\s*\(US\)", text, flags=re.IGNORECASE)
        if fallback:
            country_code, country_name = "US", "United States"

    profile_match = re.search(
        r"Payments profile ID.{0,600}?(\d{4}-\d{4}-\d{4})",
        text,
        flags=re.IGNORECASE,
    )
    profile_id = profile_match.group(1) if profile_match else ""
    if not profile_id:
        fallback_id = re.search(r"\b\d{4}-\d{4}-\d{4}\b", text)
        profile_id = fallback_id.group(0) if fallback_id else ""

    # 非英文页面（如越南语 "Hoa Kỳ (US)"、中文 "美国 (US)"）即使缺少英文
    # "Country/Region" 标题，只要页面已包含 profile ID，即可从 "名称 (XX)" 提取国家码。
    if not country_code and profile_id:
        for raw_line in (visible_text or "").splitlines():
            line = re.sub(r"\s+", " ", raw_line).strip()
            line_match = re.fullmatch(r"([^()]{2,60}?)\s*\(([A-Z]{2})\)", line)
            if line_match:
                country_name = line_match.group(1).strip(" :-")
                country_code = line_match.group(2).upper()
                break
    if not country_code and profile_id:
        labeled_match = re.search(
            r"(?:Country/Region|Quốc gia/Khu vực|Quốc gia/Vùng|国家/地区|國家/地區|国/地域|국가/지역|"
            r"Pays/région|País/región|Land/Region|Страна/регион)\s*[:：-]?\s*"
            r"([^()]{2,60}?)\s*\(([A-Z]{2})\)",
            text,
            flags=re.IGNORECASE,
        )
        if labeled_match:
            country_name = labeled_match.group(1).strip(" :-")
            country_code = labeled_match.group(2).upper()
    if not country_code and profile_id:
        localized_country = re.search(
            r"([^\n\r()]{2,60}?)\s*\(([A-Z]{2})\)",
            text,
        )
        if localized_country:
            country_name = localized_country.group(1).strip(" :-")
            country_code = localized_country.group(2).upper()
    return PaymentsSettingsSnapshot(
        country_code=country_code,
        country_name=country_name,
        profile_id=profile_id,
        raw_text=text,
    )


def parse_settings_html(page_html: str) -> PaymentsSettingsSnapshot:
    """容许仅拿到 Settings HTML 的场景，依据真实字段属性解析。"""
    raw = html.unescape(page_html or "")
    country = re.search(
        r'class="[^"]*countryselector-display-container[^"]*"[^>]*data-value="([A-Z]{2})"',
        raw,
    )
    name = re.search(r'data-initial-display-name="([^"]+)"', raw)
    profile_id = re.search(r"\b\d{4}-\d{4}-\d{4}\b", raw)
    return PaymentsSettingsSnapshot(
        country_code=country.group(1).upper() if country else "",
        country_name=html.unescape(name.group(1)) if name else "",
        profile_id=profile_id.group(0) if profile_id else "",
        raw_text="",
    )


def extract_authuser(*urls: str) -> str:
    """从 Payments URL 中提取当前 Google 账号索引 /u/{n}/。"""
    for url in urls:
        if not url:
            continue
        match = re.search(r"/(?:payments|gp/w)/u/(\d+)(?:/|$)", url)
        if match:
            return match.group(1)
        query = dict(parse_qsl(urlsplit(url).query))
        if query.get("authuser", "").isdigit():
            return query["authuser"]
    return ""


def build_wipeout_submit_url(iframe_url: str) -> str:
    """由签名的 wipeout iframe URL 构造 submit URL（捕获失败时的降级路径）。"""
    parsed = urlsplit(iframe_url)
    query = dict(parse_qsl(parsed.query, keep_blank_values=True))
    allowed = (
        "cn",
        "eo",
        "hostOrigin",
        "ipi",
        "hl",
        "mm",
        "origin",
        "si",
        "style",
        "cst",
        "wst",
    )
    submit_query = [(key, query[key]) for key in allowed if query.get(key)]
    submit_query.extend([("rt", "j"), ("s", "1")])
    path = parsed.path
    if not path.endswith("/submit"):
        path = path.rstrip("/") + "/submit"
    return urlunsplit((parsed.scheme, parsed.netloc, path, urlencode(submit_query), ""))


def cookie_jar_from_records(records: list[Any]) -> httpx.Cookies:
    """把 DrissionPage 的域级 cookies 转为 httpx CookieJar。"""
    jar = httpx.Cookies()
    for record in records or []:
        if isinstance(record, dict):
            name = str(record.get("name") or "")
            value = str(record.get("value") or "")
            domain = str(record.get("domain") or "")
            path = str(record.get("path") or "/")
        else:
            name = str(getattr(record, "name", "") or "")
            value = str(getattr(record, "value", "") or "")
            domain = str(getattr(record, "domain", "") or "")
            path = str(getattr(record, "path", "/") or "/")
        if not name or "google" not in domain:
            continue
        jar.set(name, value, domain=domain or None, path=path or "/")
    return jar


def build_google_domain_cookie_jar(cookies: Mapping[str, str]) -> httpx.Cookies:
    """仅提取 .google.com 顶域登录态 Cookie，避免跨子域发送 host-only Cookie 触发 CookieMismatch。"""
    jar = httpx.Cookies()
    for key, value in (cookies or {}).items():
        if key in GOOGLE_DOMAIN_COOKIES and value:
            jar.set(str(key), str(value), domain=".google.com", path="/")
    return jar


def format_payments_profile_id(raw: str) -> str:
    """把 12 位纯数字 Payments Profile ID 规范化为 XXXX-XXXX-XXXX。"""
    text = (raw or "").strip()
    digits = re.sub(r"[\s-]+", "", text)
    if re.fullmatch(r"\d{12}", digits):
        return f"{digits[:4]}-{digits[4:8]}-{digits[8:]}"
    return text


def _is_payments_auth_redirect_url(url: str) -> bool:
    lower = (url or "").casefold()
    return any(
        marker in lower
        for marker in (
            "accounts.google.com",
            "/signin",
            "servicelogin",
            "sessionexpired",
            "cookiemismatch",
        )
    )


def _extract_af_init_blocks(page_html: str) -> dict[str, Any]:
    blocks: dict[str, Any] = {}
    for match in _AF_CALLBACK_RE.finditer(page_html or ""):
        key = match.group(1)
        raw_data = match.group(2).strip()
        if raw_data.startswith("function(){return ") and raw_data.endswith("}"):
            raw_data = raw_data[len("function(){return ") : -1].strip()
            if raw_data.endswith(";"):
                raw_data = raw_data[:-1].strip()
        try:
            blocks[key] = json.loads(raw_data)
        except Exception:
            continue
    return blocks


def parse_payments_home_html(
    page_html: str,
    final_url: str = "",
) -> PaymentsRegionProbeResult:
    """解析 payments.google.com/gp/w/home/settings (含 reauthprompt 外壳) 的权威国家/地区。"""
    if _is_payments_auth_redirect_url(final_url):
        return PaymentsRegionProbeResult(
            status="auth_expired",
            message="Google 登录态已失效，请先重新登录该账号",
        )

    lower_url = (final_url or "").casefold()
    reauth_required = "/reauthprompt" in lower_url
    blocks = _extract_af_init_blocks(page_html)

    country_code = ""
    country_name = ""
    active_profile_id = ""
    profile_names: dict[str, str] = {}
    saw_empty_profile_list = False

    # 1. 解析 profile 列表块（实测在 ds:1，结构形如 [2, [[name, pid, token, null, "United States"]], null, active_pid]）
    for data in blocks.values():
        if not isinstance(data, list) or len(data) < 2 or not isinstance(data[1], list):
            continue
        entries = data[1]
        if (
            len(data) >= 4
            and isinstance(data[0], int)
            and entries == []
            and data[3] in (None, "")
        ):
            saw_empty_profile_list = True
            continue
        matched_entry = False
        for entry in entries:
            if not isinstance(entry, list) or len(entry) < 5:
                continue
            raw_pid = str(entry[1] or "").strip()
            if not _RAW_PROFILE_ID_RE.fullmatch(raw_pid):
                continue
            matched_entry = True
            norm_pid = format_payments_profile_id(raw_pid)
            cname = str(entry[4] or "").strip()
            if cname:
                profile_names[norm_pid] = cname
        if matched_entry and len(data) >= 4 and isinstance(data[3], str):
            cand_pid = data[3].strip()
            if _RAW_PROFILE_ID_RE.fullmatch(cand_pid):
                active_profile_id = format_payments_profile_id(cand_pid)

    # 2. 解析当前活跃 profile 配置块（实测在 ds:0，结构形如 [pid, [...], [buyertos_url, ...], "US", ...]）
    for data in blocks.values():
        if not isinstance(data, list) or len(data) < 4:
            continue
        raw_pid = str(data[0] or "").strip()
        if not _RAW_PROFILE_ID_RE.fullmatch(raw_pid):
            continue
        norm_pid = format_payments_profile_id(raw_pid)
        cand_code = str(data[3] or "").strip().upper()
        if _ISO2_RE.fullmatch(cand_code) and cand_code != "ZZ":
            country_code = cand_code
            active_profile_id = active_profile_id or norm_pid
            break
        # 兜底：从 buyertos 法律链接的 gl=XX 提取国家码
        if isinstance(data[2], list):
            for item in data[2]:
                if not isinstance(item, str) or "buyertos" not in item:
                    continue
                gl_match = re.search(r"[?&]gl=([A-Z]{2})\b", item)
                if gl_match and gl_match.group(1) != "ZZ":
                    country_code = gl_match.group(1)
                    active_profile_id = active_profile_id or norm_pid
                    break
        if country_code:
            break

    if active_profile_id and active_profile_id in profile_names:
        country_name = profile_names[active_profile_id]
    elif not country_name and len(profile_names) == 1:
        sole_pid, sole_name = next(iter(profile_names.items()))
        active_profile_id = active_profile_id or sole_pid
        country_name = sole_name

    if country_code:
        display = f"{country_name} ({country_code})" if country_name else country_code
        return PaymentsRegionProbeResult(
            status="detected",
            country_code=country_code,
            country_name=country_name,
            profile_id=active_profile_id,
            reauth_required=reauth_required,
            message=f"已实测地区：{display}",
        )

    # 3. 兜底解析直接渲染的 Settings HTML 属性
    html_snapshot = parse_settings_html(page_html)
    if html_snapshot.country_code:
        pid = format_payments_profile_id(html_snapshot.profile_id)
        display = (
            f"{html_snapshot.country_name} ({html_snapshot.country_code})"
            if html_snapshot.country_name
            else html_snapshot.country_code
        )
        return PaymentsRegionProbeResult(
            status="detected",
            country_code=html_snapshot.country_code,
            country_name=html_snapshot.country_name,
            profile_id=pid,
            reauth_required=reauth_required,
            message=f"已实测地区：{display}",
        )

    # 4. 已登录 payments.google.com 但无任何付款资料
    lower_html = (page_html or "").casefold()
    if (
        "/signup" in lower_url
        or "/welcome" in lower_url
        or saw_empty_profile_list
        or "add a payment method" in lower_html
        or "no payments profile" in lower_html
    ):
        return PaymentsRegionProbeResult(
            status="no_profile",
            reauth_required=reauth_required,
            message="账号当前无 Google Payments 付款资料",
        )

    return PaymentsRegionProbeResult(
        status="error",
        reauth_required=reauth_required,
        message="未能从 Payments 页面解析出地区信息",
    )


def fetch_payments_region_by_cookies(
    cookies: Mapping[str, str],
    *,
    proxy: str | None = None,
    user_agent: str = "",
    timeout: float = 20.0,
) -> PaymentsRegionProbeResult:
    """使用已保存的 Google Cookies 纯 HTTP 探测账号权威 Payments 地区（无需浏览器）。"""
    if not cookies or not any(cookies.get(k) for k in _REQUIRED_GOOGLE_AUTH_COOKIES):
        return PaymentsRegionProbeResult(
            status="auth_expired",
            message="缺少有效的 Google 登录态 Cookies，请先登录",
        )

    jar = build_google_domain_cookie_jar(cookies)
    headers = {
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
        "User-Agent": user_agent
        or "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    }
    client_kwargs: dict[str, Any] = {
        "cookies": jar,
        "headers": headers,
        "follow_redirects": True,
        "timeout": httpx.Timeout(timeout, connect=10.0),
    }
    if proxy:
        client_kwargs["proxy"] = proxy

    try:
        check_active_cancel()
        with httpx.Client(**client_kwargs) as client:
            unregister = register_httpx_client_cancel(client)
            try:
                response = client.get(f"{PAYMENTS_BASE_URL}{PAYMENTS_SETTINGS_PATH}?hl=en")
            finally:
                unregister()
    except CancelledError:
        raise
    except httpx.RequestError as exc:
        check_active_cancel()
        return PaymentsRegionProbeResult(
            status="error",
            message=f"请求 Payments 失败: {exc}",
        )
    except Exception:
        check_active_cancel()
        raise

    if response.status_code >= 400:
        return PaymentsRegionProbeResult(
            status="error",
            message=f"Payments 接口返回 HTTP {response.status_code}",
        )
    return parse_payments_home_html(response.text, str(response.url))


class PaymentsAPI:
    """对已捕获的 Payments 协议请求执行 httpx 重放。"""

    def __init__(self, cookies: httpx.Cookies | dict[str, str], *, user_agent: str = ""):
        if isinstance(cookies, dict):
            jar = httpx.Cookies()
            for key, value in cookies.items():
                jar.set(key, value)
            cookies = jar
        self.client = httpx.Client(
            cookies=cookies,
            follow_redirects=True,
            timeout=httpx.Timeout(60.0, connect=15.0),
            headers={
                "Accept": "*/*",
                "Accept-Language": "en-US,en;q=0.9",
                "User-Agent": user_agent
                or "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
                "Origin": PAYMENTS_BASE_URL,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        self._unregister_cancel = register_httpx_client_cancel(self.client)

    def __enter__(self) -> PaymentsAPI:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        unreg = getattr(self, "_unregister_cancel", None)
        if callable(unreg):
            self._unregister_cancel = None
            unreg()
        self.client.close()

    def replay(self, captured: CapturedRequest, *, referer: str = "") -> httpx.Response:
        headers = dict(captured.headers)
        # 请求体可能已由协议层重建；长度、Host 与 Cookie 必须由 httpx 按本次
        # 请求重新计算/注入，不能沿用浏览器捕获时的旧值。
        for key in tuple(headers):
            if key.lower() in {"content-length", "host", "cookie"}:
                headers.pop(key, None)
        lower_keys = {key.lower() for key in headers}
        if "content-type" not in lower_keys:
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        if referer and "referer" not in lower_keys:
            headers["Referer"] = referer
        try:
            check_active_cancel()
            response = self.client.request(
                captured.method,
                captured.url,
                content=captured.body.encode("utf-8"),
                headers=headers,
            )
        except CancelledError:
            raise
        except httpx.RequestError as exc:
            check_active_cancel()
            raise PaymentsProtocolError(f"Payments 协议请求失败: {exc}") from exc
        except Exception:
            check_active_cancel()
            raise
        final_url = str(response.url).casefold()
        if (
            "accounts.google.com" in final_url
            or "/signin" in final_url
            or "servicelogin" in final_url
            or "sessionexpired" in final_url
        ):
            raise PaymentsAuthError("Google 登录态已失效，请先重新登录该账号")
        if response.status_code >= 400:
            raise PaymentsProtocolError(
                f"Payments 协议请求失败: HTTP {response.status_code}"
            )
        return response


__all__ = [
    "CapturedRequest",
    "GOOGLE_DOMAIN_COOKIES",
    "PAYMENTS_BASE_URL",
    "PAYMENTS_SETTINGS_PATH",
    "PaymentsAPI",
    "PaymentsAuthError",
    "PaymentsFrameState",
    "PaymentsPageStateError",
    "PaymentsProtocolError",
    "PaymentsRegionProbeResult",
    "PaymentsSettingsSnapshot",
    "SAVE_INSTRUMENT_URL_PATTERN",
    "SaveInstrumentResult",
    "WIPEOUT_SUBMIT_URL_PATTERN",
    "build_close_payload",
    "build_google_domain_cookie_jar",
    "build_instrument_payload",
    "build_wipeout_submit_url",
    "cookie_jar_from_records",
    "describe_captured_instrument_structure",
    "extract_authuser",
    "fetch_payments_region_by_cookies",
    "format_payments_profile_id",
    "parse_payments_frame_state",
    "parse_payments_home_html",
    "parse_save_response",
    "parse_settings_html",
    "parse_settings_text",
    "rebuild_close_payload",
    "rebuild_instrument_payload",
]
