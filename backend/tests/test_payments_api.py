import json
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from core.parsing import with_google_hl
from services.payments_api import (
    PaymentsPageStateError,
    build_close_payload,
    build_instrument_payload,
    build_wipeout_submit_url,
    cookie_jar_from_records,
    describe_captured_instrument_structure,
    extract_authuser,
    parse_payments_frame_state,
    parse_save_response,
    parse_settings_text,
    rebuild_close_payload,
    rebuild_instrument_payload,
)


def _frame_html(context: list, *, xsrf: str = "xsrf-token", form_token: str = "CBE=") -> str:
    raw = json.dumps(context, separators=(",", ":")).replace('"', "&quot;")
    session = "session-token" if context[0] == 182 else "context-token"
    return (
        f'<div class="page-body" data-response-context="{raw}" '
        f'data-session-data="{session}">'
        f'<div id="creditCardForm-1" data-data-token="{form_token}"></div>'
        f'<input id="xsrf" name="xsrf" value="{xsrf}">'
        "</div>"
    )


def test_parse_frame_and_build_close_payload():
    context = [124, "context-token", None, []]
    html = _frame_html(context).replace(
        '<div id="creditCardForm-1" data-data-token="CBE="></div>',
        '<div id="confirmationForm-1" data-data-token="CCg="></div>',
    )

    state = parse_payments_frame_state(html)
    fields = build_close_payload(state)
    msg = json.loads(fields["msg"])

    assert state.response_context_token == "context-token"
    assert fields["xsrf"] == "xsrf-token"
    assert msg[0][1] == "context-token"
    assert msg[1][1][0][0] == "confirmationForm-1"
    assert msg[1][1][0][1] == "CCg="
    assert (
        msg[1][1][0][2][5][1][0][1]
        == "WIPEOUT_REASON_DECLINE_TO_STATE"
    )


def test_build_instrument_payload_keeps_card_fields_outside_msg():
    state = parse_payments_frame_state(
        _frame_html([182, "context-token"], xsrf="save-xsrf", form_token="secure-data")
    )
    fields = build_instrument_payload(
        state,
        {
            "country": "US",
            "cardholder_name": "Test Cardholder",
            "address_line1": "1 Main Street",
            "address_line2": "Apt 2",
            "city": "Jersey City",
            "state": "NJ",
            "postal_code": "07310",
            "card_number": "4242 4242 4242 4242",
            "card_cvc": "123",
            "expiry_month": 11,
            "expiry_year": 2029,
        },
        widget_token="!dynamic-widget",
    )
    msg = json.loads(fields["msg"])

    assert fields["3.1.0.0"] == "4242424242424242"
    assert fields["3.1.0.1"] == "123"
    assert msg[0][1] == "session-token"
    assert msg[0][3][1][3][0] == "!dynamic-widget"
    card = msg[3][1][0]
    assert card[0] == "__secure_field__4fa1d0a7"
    assert card[2:4] == [11, 2029]
    assert card[5] == "4242"
    assert card[8] == "Test Cardholder"
    assert card[9][0][0] == "US"
    assert card[9][0][2] == "NJ"
    assert card[9][0][13] == ["1 Main Street", "Apt 2"]
    assert card[9][4] == "billingAddress"
    assert card[9][7] == 2001
    assert card[10] == "secure-data"


def test_rebuild_close_payload_replaces_protocol_fields_and_preserves_extras():
    state = parse_payments_frame_state(
        _frame_html(
            [124, "fresh-context-token"],
            xsrf="fresh-xsrf",
            form_token="fresh-form-token",
        ).replace(
            '<div id="creditCardForm-1" data-data-token="fresh-form-token"></div>',
            '<div id="confirmationForm-1" data-data-token="fresh-form-token"></div>',
        )
    )
    captured_body = urlencode({
        "xsrf": "browser-xsrf",
        "msg": "[]",
        "compat-field": "keep-me",
    })

    fields = rebuild_close_payload(captured_body, state)
    msg = json.loads(fields["msg"])

    assert fields["xsrf"] == "fresh-xsrf"
    assert fields["compat-field"] == "keep-me"
    assert msg[0][1] == "fresh-context-token"
    assert msg[1][1][0][0] == "confirmationForm-1"
    assert msg[1][1][0][1] == "fresh-form-token"


def test_rebuild_instrument_payload_uses_server_config_and_browser_dynamic_tokens():
    state = parse_payments_frame_state(
        _frame_html([182, "context-token"], xsrf="save-xsrf", form_token="secure-data")
    )
    browser_config = {
        "country": "US",
        "cardholder_name": "Browser Value",
        "address_line1": "Old Street",
        "address_line2": "",
        "city": "Old City",
        "state": "NY",
        "postal_code": "10001",
        "card_number": "4000000000000002",
        "card_cvc": "999",
        "expiry_month": 1,
        "expiry_year": 2028,
    }
    captured_fields = build_instrument_payload(
        state,
        browser_config,
        widget_token="!dynamic-widget",
        telemetry="telemetry-token",
    )
    captured_fields["compat-field"] = "keep-me"

    server_config = {
        "country": "US",
        "cardholder_name": "Server Cardholder",
        "address_line1": "1 Main Street",
        "address_line2": "Apt 2",
        "city": "Jersey City",
        "state": "NJ",
        "postal_code": "07310",
        "card_number": "4242 4242 4242 4242",
        "card_cvc": "123",
        "expiry_month": 11,
        "expiry_year": 2029,
    }

    fields = rebuild_instrument_payload(
        urlencode(captured_fields),
        server_config,
    )
    msg = json.loads(fields["msg"])
    card = msg[3][1][0]

    # 浏览器生成的动态令牌与兼容字段保留
    assert fields["xsrf"] == "save-xsrf"
    assert fields["kt"] == "telemetry-token"
    assert fields["compat-field"] == "keep-me"
    assert msg[0][1] == "session-token"
    assert msg[0][3][1][3][0] == "!dynamic-widget"
    assert card[10] == "secure-data"

    # 实际卡数据和账单地址以服务端配置为准
    assert fields["3.1.0.0"] == "4242424242424242"
    assert fields["3.1.0.1"] == "123"
    assert card[2:4] == [11, 2029]
    assert card[5] == "4242"
    assert card[8] == "Server Cardholder"
    assert card[9][0][0] == "US"
    assert card[9][0][2] == "NJ"
    assert card[9][0][4] == "Jersey City"
    assert card[9][0][11] == "07310"
    assert card[9][0][13] == ["1 Main Street", "Apt 2"]
    assert card[9][4] == "billingAddress"
    assert card[9][7] == 2001


def test_rebuild_instrument_payload_rejects_missing_dynamic_token():
    with pytest.raises(PaymentsPageStateError, match="msg"):
        rebuild_instrument_payload("xsrf=1", {})


def test_rebuild_instrument_payload_handles_real_efe_address_form_and_preserves_tokens():
    """还原真实 /efe/payments/u/0/instrument_manager_save_page 的 2 层 AddressFormValue。"""
    real_msg = [
        [
            None,
            "live-session-data",
            None,
            [None, [None, None, None, ["!live-bg-token"]]],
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
                    1,
                    2028,
                    None,
                    "0002",
                    None,
                    "__s7e_data__61bb463a",
                    "Browser Name",
                    [
                        [
                            "US",
                            None,
                            "NY",
                            None,
                            "New York",
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            "10001",
                            None,
                            ["10 Old Ave"],
                        ],
                        None,
                        None,
                        None,
                        "billingAddress",
                        "addr-token-xyz",
                        "form-data-token-xyz",
                        2001,
                    ],
                    "card-type-token",
                    "0.buyertos/US/7/1/en,0.privacynotice/ZZ/5/12/en",
                    "creditCardForm-1",
                ]
            ],
        ],
    ]
    captured_body = urlencode(
        {
            "xsrf": "live-xsrf",
            "3.1.0.0": "4000000000000002",
            "3.1.0.1": "999",
            "kt": "live-kt",
            "msg": json.dumps(real_msg, separators=(",", ":")),
        }
    )
    server_config = {
        "country": "US",
        "cardholder_name": "Cardholder",
        "address_line1": "525 Washington Boulevard",
        "address_line2": "",
        "city": "Jersey City",
        "state": "NJ",
        "postal_code": "07310",
        "card_number": "4242 4242 4242 4242",
        "card_cvc": "720",
        "expiry_month": 11,
        "expiry_year": 2029,
    }

    fields = rebuild_instrument_payload(captured_body, server_config)
    msg = json.loads(fields["msg"])
    card = msg[3][1][0]

    assert fields["3.1.0.0"] == "4242424242424242"
    assert fields["3.1.0.1"] == "720"
    assert fields["kt"] == "live-kt"
    assert card[2:4] == [11, 2029]
    assert card[5] == "4242"
    assert card[8] == "Cardholder"
    assert card[9][0][0] == "US"
    assert card[9][0][2] == "NJ"
    assert card[9][0][4] == "Jersey City"
    assert card[9][0][11] == "07310"
    assert card[9][0][13] == ["525 Washington Boulevard"]
    assert card[9][4] == "billingAddress"
    assert card[9][5] == "addr-token-xyz"
    assert card[9][6] == "form-data-token-xyz"
    assert card[9][7] == 2001
    assert card[10] == "card-type-token"
    # 浏览器实时法律条款版本已匹配 US，应原样保留
    assert card[11] == "0.buyertos/US/7/1/en,0.privacynotice/ZZ/5/12/en"


def test_rebuild_instrument_payload_pads_short_postal_address():
    """PostalAddress 被 Closure 省略尾部空字段（len < 14）时应自动补齐到 14 位。"""
    short_msg = [
        [None, "s", None, [None, [None, None, None, ["!bg-short"]]]],
        None,
        None,
        [
            None,
            [
                [
                    "__secure_field__4fa1d0a7",
                    "__secure_field__4fa1d0a7",
                    1,
                    2028,
                    None,
                    "0002",
                    None,
                    "__s7e_data__61bb463a",
                    "Old",
                    [
                        ["US", None, None, None, None, None, None, None, None, None, None, "10001"],
                        None,
                        None,
                        None,
                        "billingAddress",
                        None,
                        None,
                        2001,
                    ],
                    "tok",
                    "0.buyertos/GB/6/22/en,0.privacynotice/ZZ/5/12/en-GB",
                    "creditCardForm-1",
                ]
            ],
        ],
    ]
    captured_body = urlencode({"xsrf": "x", "msg": json.dumps(short_msg)})
    fields = rebuild_instrument_payload(
        captured_body,
        {
            "country": "US",
            "cardholder_name": "Cardholder",
            "address_line1": "525 Washington Boulevard",
            "city": "Jersey City",
            "state": "NJ",
            "postal_code": "07310",
            "card_number": "4242424242424242",
            "card_cvc": "720",
            "expiry_month": 11,
            "expiry_year": 2029,
        },
    )
    card = json.loads(fields["msg"])[3][1][0]
    assert len(card[9][0]) == 14
    assert card[9][0][0] == "US"
    assert card[9][0][2] == "NJ"
    assert card[9][0][4] == "Jersey City"
    assert card[9][0][11] == "07310"
    assert card[9][0][13] == ["525 Washington Boulevard"]
    assert card[11] == "0.buyertos/US/6/22/en,0.privacynotice/ZZ/5/12/en-GB"


def test_rebuild_instrument_payload_supports_customer_form_wrapper_and_legacy_nesting():
    """兼容 CustomerFormValue (msg[3][0][0][0]) 与历史三层账单地址结构。"""
    legacy_billing = [
        [
            ["US", None, "NY", None, "Old", None, None, None, None, None, None, "10001", None, ["Old"]],
            None,
            None,
            None,
            "billingAddress",
            None,
            None,
            2001,
        ]
    ]
    legal_addr = [
        ["GB"],
        None,
        None,
        None,
        "legalAddress",
        None,
        None,
        2001,
    ]
    card_form = [
        "__secure_field__4fa1d0a7",
        "__secure_field__4fa1d0a7",
        1,
        2028,
        None,
        "0002",
        None,
        "__s7e_data__61bb463a",
        "Old",
        legacy_billing,
        "tok",
        "0.buyertos/US/6/22/en",
        "creditCardForm-1",
    ]
    customer_msg = [
        [None, "s", None, [None, [None, None, None, ["!bg-cust"]]]],
        None,
        None,
        [
            [
                [card_form],
                None,
                None,
                legal_addr,
                "GB",
            ]
        ],
    ]
    captured_body = urlencode(
        {
            "xsrf": "x",
            "3.0.0.0.0": "4000000000000002",
            "3.0.0.0.1": "999",
            "msg": json.dumps(customer_msg),
        }
    )
    fields = rebuild_instrument_payload(
        captured_body,
        {
            "country": "US",
            "cardholder_name": "Cardholder",
            "address_line1": "525 Washington Boulevard",
            "city": "Jersey City",
            "state": "NJ",
            "postal_code": "07310",
            "card_number": "4242424242424242",
            "card_cvc": "720",
            "expiry_month": 11,
            "expiry_year": 2029,
        },
    )
    rebuilt = json.loads(fields["msg"])
    assert fields["3.0.0.0.0"] == "4242424242424242"
    assert fields["3.0.0.0.1"] == "720"
    assert rebuilt[3][0][0][0][9][0][0][13] == ["525 Washington Boulevard"]
    assert rebuilt[3][0][3][0][0] == "US"
    assert rebuilt[3][0][3][0][13] == ["525 Washington Boulevard"]
    assert rebuilt[3][0][4] == "US"


def test_rebuild_instrument_payload_rejects_missing_billing_address():
    bad_msg = [
        [None, "s", None, [None, [None, None, None, ["!bg-bad"]]]],
        None,
        None,
        [
            None,
            [
                [
                    "__secure_field__4fa1d0a7",
                    "__secure_field__4fa1d0a7",
                    1,
                    2028,
                    None,
                    "0002",
                    None,
                    "__s7e_data__61bb463a",
                    "Old",
                    None,
                    "tok",
                    "0.buyertos/US/6/22/en",
                    "creditCardForm-1",
                ]
            ],
        ],
    ]
    with pytest.raises(PaymentsPageStateError, match="缺少账单地址结构"):
        rebuild_instrument_payload(
            urlencode({"xsrf": "x", "msg": json.dumps(bad_msg)}),
            {
                "country": "US",
                "cardholder_name": "Cardholder",
                "address_line1": "1 Main",
                "city": "Jersey City",
                "state": "NJ",
                "postal_code": "07310",
                "card_number": "4242424242424242",
                "card_cvc": "720",
                "expiry_month": 11,
                "expiry_year": 2029,
            },
        )


def test_describe_captured_instrument_structure_redacts_all_values():
    body = urlencode(
        {
            "xsrf": "secret-xsrf-value",
            "3.1.0.0": "4242424242424242",
            "3.1.0.1": "720",
            "msg": json.dumps([["!secret-widget", "Secret Cardholder", ["525 Washington Blvd"]]]),
        }
    )
    summary = describe_captured_instrument_structure(body)
    assert "keys=['3.1.0.0', '3.1.0.1', 'msg', 'xsrf']" in summary
    assert "list(1)[list(3)[str(14),str(17),list(1)[str(19)]]]" in summary
    for secret in ("secret-xsrf", "4242", "720", "secret-widget", "Secret Cardholder", "Washington"):
        assert secret not in summary


def test_parse_save_response_recognizes_issuer_decline():
    result = parse_save_response(
        ")]}'\n[null,null,[\"Your card's issuer declined this request. "
        "[OR-CCSEH-25]\",null,null,null,1],[2456,\"id\"]]"
    )

    assert result.payment_method_rejected is True
    assert result.provider_error_code == "OR-CCSEH-25"
    assert result.accepted is False
    assert "issuer declined" in result.message


def test_parse_save_response_classifies_other_card_gateway_codes():
    result = parse_save_response(
        ")]}'\n[null,null,[\"Your request failed. Use a different payment method. "
        "[OR-CCSEH-21]\",1]]"
    )

    assert result.payment_method_rejected is True
    assert result.provider_error_code == "OR-CCSEH-21"
    assert result.accepted is False


def test_parse_settings_text_reads_authoritative_country():
    text = (
        "Payments profile ID The Payments profile ID identifies the legal entity. "
        "7343-3662-7548 Country/Region United States (US) Address 1 Main Street"
    )
    snapshot = parse_settings_text(text)

    assert snapshot.country_code == "US"
    assert snapshot.country_name == "United States"
    assert snapshot.profile_id == "7343-3662-7548"


def test_parse_settings_text_handles_vietnamese_settings():
    multiline = (
        "ID hồ sơ thanh toán\n"
        "7343-3662-7548\n"
        "Quốc gia/Khu vực\n"
        "Hoa Kỳ (US)\n"
    )
    snap_multi = parse_settings_text(multiline)
    assert snap_multi.country_code == "US"
    assert snap_multi.country_name == "Hoa Kỳ"
    assert snap_multi.profile_id == "7343-3662-7548"

    singleline = "ID hồ sơ thanh toán 7343-3662-7548 Quốc gia/Khu vực Hoa Kỳ (US) Địa chỉ 1 Main Street"
    snap_single = parse_settings_text(singleline)
    assert snap_single.country_code == "US"
    assert snap_single.country_name == "Hoa Kỳ"
    assert snap_single.profile_id == "7343-3662-7548"


def test_with_google_hl_adds_or_replaces_language_param():
    assert (
        with_google_hl("https://payments.google.com/gp/w/home/settings")
        == "https://payments.google.com/gp/w/home/settings?hl=en"
    )
    assert (
        with_google_hl("https://payments.google.com/gp/w/home/settings?hl=vi&sctid=42#top")
        == "https://payments.google.com/gp/w/home/settings?sctid=42&hl=en#top"
    )
    assert with_google_hl("") == ""


def test_url_helpers_and_cookie_jar():
    assert extract_authuser("https://payments.google.com/gp/w/u/3/home/settings") == "3"
    submit = build_wipeout_submit_url(
        "https://payments.google.com/payments/u/3/wipeout"
        "?cn=%24p_test&si=99&hl=en&wst=123&cst=456&fms=true&ebp=opaque"
    )
    parsed = urlsplit(submit)
    query = parse_qs(parsed.query)
    assert parsed.path == "/payments/u/3/wipeout/submit"
    assert query["si"] == ["99"]
    assert query["rt"] == ["j"]
    assert query["s"] == ["1"]
    assert "fms" not in query and "ebp" not in query

    jar = cookie_jar_from_records([
        {"name": "SID", "value": "abc", "domain": ".google.com", "path": "/"},
        {"name": "ignored", "value": "x", "domain": ".example.com", "path": "/"},
    ])
    assert isinstance(jar, httpx.Cookies)
    assert jar.get("SID") == "abc"
    assert jar.get("ignored") is None


def test_payments_api_replay_preserves_case_insensitive_headers():
    from services.payments_api import CapturedRequest, PaymentsAPI

    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, text="ok")

    api = PaymentsAPI({})
    api.client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        api.replay(
            CapturedRequest(
                url="https://payments.google.com/payments/u/0/embedded/instrument_manager_save_page",
                body="xsrf=1",
                headers={
                    "content-type": "application/x-www-form-urlencoded;charset=UTF-8",
                    "Content-Length": "999",
                    "Cookie": "stale" + "-browser-cookie",
                },
            ),
            referer="https://payments.google.com/payments/u/0/embedded/instrument_manager",
        )
    finally:
        api.client.close()

    assert captured_headers["content-type"] == "application/x-www-form-urlencoded;charset=UTF-8"
    assert captured_headers["referer"].endswith("/embedded/instrument_manager")
    assert captured_headers["content-length"] == "6"
    assert "stale" not in captured_headers.get("cookie", "")
