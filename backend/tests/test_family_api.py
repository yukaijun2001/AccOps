"""FamilyAPI 关键纯函数测试: parse_response + extract_tokens"""
import json
from types import SimpleNamespace

import pytest

from services.family_api import (
    FamilyAPI,
    FamilyRegionMismatchError,
    TokenError,
    extract_tokens,
    parse_response,
)

# ── parse_response ─────────────────────────────────────────


def test_parse_response_handles_xssi_prefix():
    """batchexecute 响应以 ")]}'" XSSI 前缀开头，应被剥离。"""
    rpc_id = "DmVhMc"
    inner = json.dumps([[1, 2, 3]])
    outer = json.dumps([["wrb.fr", rpc_id, inner, None, None, "generic"]])
    text = ")]}'\n34\n" + outer

    result = parse_response(text, rpc_id)
    assert result == [[1, 2, 3]]


def test_parse_response_returns_none_when_rpc_id_missing():
    text = ")]}'\n34\n" + json.dumps([["wrb.fr", "OTHER_RPC", "[]", None, None, "generic"]])
    assert parse_response(text, "DmVhMc") is None


def test_parse_response_returns_none_for_malformed_json():
    text = ")]}'\nnot-valid-json\n"
    assert parse_response(text, "DmVhMc") is None


def test_parse_response_skips_numeric_lines():
    """batchexecute 在数据帧之间会插入数字 (chunk size)，应跳过。"""
    rpc_id = "V2esPe"
    inner = json.dumps({"members": ["a", "b"]})
    outer = json.dumps([["wrb.fr", rpc_id, inner, None, None, "generic"]])
    text = ")]}'\n42\n" + outer + "\n100\n"

    result = parse_response(text, rpc_id)
    assert result == {"members": ["a", "b"]}


def test_parse_response_handles_inline_json_payload():
    """内层数据有时是已解析的对象，而非字符串。"""
    rpc_id = "Csu7b"
    outer = json.dumps([["wrb.fr", rpc_id, [1, 2, 3], None, None, "generic"]])
    text = ")]}'\n" + outer

    result = parse_response(text, rpc_id)
    assert result == [1, 2, 3]


# ── extract_tokens ─────────────────────────────────────────


def test_extract_tokens_finds_all_three():
    # 真实 WIZ_global_data 是紧凑 JSON，无空格
    html = 'var WIZ_global_data = {"SNlM0e":"AT-TOKEN-VALUE","FdrFJe":"FSID-VALUE","cfb2h":"BL-VALUE"};'
    tokens = extract_tokens(html)
    assert tokens == {
        "at": "AT-TOKEN-VALUE",
        "f.sid": "FSID-VALUE",
        "bl": "BL-VALUE",
    }


def test_extract_tokens_returns_empty_when_no_match():
    assert extract_tokens("<html><body>nothing here</body></html>") == {}


def test_extract_tokens_handles_partial_match():
    """只有 at 没有其他时，应只返回 at。"""
    tokens = extract_tokens('"SNlM0e":"only-at"')
    assert tokens == {"at": "only-at"}


def test_accept_invite_distinguishes_expired_google_session():
    """会话失效页面不能被误报为“没有待接受的邀请”。"""
    api = object.__new__(FamilyAPI)
    api.client = SimpleNamespace(
        get=lambda _url: SimpleNamespace(
            url="https://accounts.google.com/info/sessionexpired",
            text="session expired",
        ),
    )

    with pytest.raises(TokenError, match="登录状态已失效"):
        api.accept_invite()


def test_accept_invite_distinguishes_region_mismatch():
    """加入错误页不能因为缺少 XSRF token 被误报为登录状态失效。"""
    api = object.__new__(FamilyAPI)
    responses = iter([
        SimpleNamespace(
            url="https://myaccount.google.com/family/pendinginvitations",
            text='href="/family/join/t/invite-token"',
        ),
        SimpleNamespace(
            url="https://myaccount.google.com/family/join/error/t/invite-token",
            text=(
                "Can't join Family Group. It looks like you're not in the same "
                "country as the person who invited you."
            ),
            raise_for_status=lambda: None,
        ),
    ])
    api.client = SimpleNamespace(get=lambda _url: next(responses))

    with pytest.raises(FamilyRegionMismatchError, match="不在同一个国家/地区"):
        api.accept_invite()


def _members_info(current_user_id: str) -> dict:
    return {
        "has_family": True,
        "members": [
            {
                "name": "Member User",
                "user_id": "member-id",
                "avatar_url": "",
                "email": "member@gmail.com",
                "role": 3,
                "role_name": "member",
                "pending": False,
                "invitation_id": None,
            },
            {
                "name": "Admin User",
                "user_id": "admin-id",
                "avatar_url": "",
                "email": "admin@gmail.com",
                "role": 1,
                "role_name": "admin",
                "pending": False,
                "invitation_id": None,
            },
        ],
        "member_count": 2,
        "current_user_id": current_user_id,
        "family_group_id": "family-group-123",
        "remaining_slots": 4,
    }


def test_query_members_uses_current_user_role_for_is_admin():
    api = object.__new__(FamilyAPI)
    payload = [[
        None,
        [
            [["Member User", "member-id", None, "Member", "User", "member@gmail.com"], 3, None],
            [["Admin User", "admin-id", None, "Admin", "User", "admin@gmail.com"], 1, None],
        ],
        1,
        None,
        None,
        None,
        None,
        [[4, None, None, 1]],
        "family-group-123",
    ], 3, "member-id", 4, True, False]
    api._rpc = lambda *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": payload,
    }

    info = api.query_members()

    assert info["is_admin"] is False
    assert info["current_user_id"] == "member-id"
    assert info["member_count"] == 2


def test_accept_invite_verifies_membership_when_rpc_omits_group_id():
    api = object.__new__(FamilyAPI)
    api.client = SimpleNamespace(
        get=lambda _url: SimpleNamespace(
            url="https://myaccount.google.com/family/pendinginvitations",
            text='href="/family/join/t/invite-token"',
        ),
    )
    api.refresh_tokens = lambda *_args, **_kwargs: None
    api._rpc = lambda *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
    }
    api.query_members = lambda: _members_info("member-id")

    result = api.accept_invite()

    assert result["success"] is True
    assert result["family_group_id"] == "family-group-123"


def test_accept_invite_is_idempotent_when_already_joined():
    api = object.__new__(FamilyAPI)
    api.client = SimpleNamespace(
        get=lambda _url: SimpleNamespace(
            url="https://myaccount.google.com/general-light",
            text="no pending invitation link",
        ),
    )
    api.query_members = lambda: _members_info("member-id")

    result = api.accept_invite()

    assert result["success"] is True
    assert result["family_group_id"] == "family-group-123"
    assert result["already_joined"] is True


def test_accept_invite_reports_unconfirmed_join_without_blaming_region():
    api = object.__new__(FamilyAPI)
    api.client = SimpleNamespace(
        get=lambda _url: SimpleNamespace(
            url="https://myaccount.google.com/family/pendinginvitations",
            text='href="/family/join/t/invite-token"',
        ),
    )
    api.refresh_tokens = lambda *_args, **_kwargs: None
    api._rpc = lambda *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
    }
    api._wait_for_current_membership = lambda *_args, **_kwargs: None

    result = api.accept_invite()

    assert result["success"] is False
    assert "国家/地区" not in result["error"]
    assert "未确认生效" in result["error"]
