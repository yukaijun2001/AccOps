import json
from urllib.parse import parse_qs, urlsplit

import httpx

from core.parsing import with_google_hl
from services.payments_api import (
    build_close_payload,
    build_instrument_payload,
    build_wipeout_submit_url,
    cookie_jar_from_records,
    extract_authuser,
    parse_payments_frame_state,
    parse_save_response,
    parse_settings_text,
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
    assert card[9][0][0][0] == "US"
    assert card[9][0][0][2] == "NJ"
    assert card[9][0][0][13] == ["1 Main Street", "Apt 2"]
    assert card[10] == "secure-data"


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
                headers={"content-type": "application/x-www-form-urlencoded;charset=UTF-8"},
            ),
            referer="https://payments.google.com/payments/u/0/embedded/instrument_manager",
        )
    finally:
        api.client.close()

    assert captured_headers["content-type"] == "application/x-www-form-urlencoded;charset=UTF-8"
    assert captured_headers["referer"].endswith("/embedded/instrument_manager")
