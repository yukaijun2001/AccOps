"""FamilyAPI 关键纯函数测试: parse_response + extract_tokens"""
import json
from types import SimpleNamespace

import pytest

from services.family_api import (
    FamilyAPI,
    FamilyRegionMismatchError,
    RPCError,
    TokenError,
    extract_tokens,
    parse_response,
    parse_rpc_error,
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


def test_parse_rpc_error_extracts_wrb_error_and_er_frame():
    wrb_err = ")]}'\n" + json.dumps([[
        "wrb.fr",
        "xN05r",
        None,
        None,
        None,
        [9, None, [["type.googleapis.com/google.rpc.ErrorInfo", ["ALREADY_IN_FAMILY"]]]],
        "generic",
    ]])
    err = parse_rpc_error(wrb_err, "xN05r")
    assert err is not None
    assert err["kind"] == "wrb.fr"
    assert err["code"] == 9
    assert "ALREADY_IN_FAMILY" in err["details"]

    er_frame = ")]}'\n" + json.dumps([["er", None, None, None, None, 400, None, None, None, 3]])
    err2 = parse_rpc_error(er_frame, "xN05r")
    assert err2 is not None
    assert err2["kind"] == "er"
    assert err2["code"] == 400

    ok_frame = ")]}'\n" + json.dumps([["wrb.fr", "xN05r", json.dumps([None, [["inv-1"]]]), None, None, None, "generic"]])
    assert parse_rpc_error(ok_frame, "xN05r") is None


def test_refresh_tokens_detects_auth_redirect_via_redirect_history():
    api = object.__new__(FamilyAPI)
    api._tokens = {}
    api.client = SimpleNamespace(
        get=lambda _url: SimpleNamespace(
            url="https://support.google.com/accounts/answer/32050?hl=en",
            history=[SimpleNamespace(url="https://accounts.google.com/ServiceLogin?continue=...")],
            text="Clear cache & cookies",
            raise_for_status=lambda: None,
        ),
    )

    with pytest.raises(TokenError, match="登录状态已失效"):
        api.refresh_tokens()


def _admin_members_info(
    *,
    has_family: bool = True,
    is_admin: bool = True,
    remaining_slots: int = 4,
    extra_members: list[dict] | None = None,
) -> dict:
    members = [
        {
            "name": "Owner",
            "user_id": "owner-id",
            "avatar_url": "",
            "email": "Owner.User517@gmail.com",
            "role": 1,
            "role_name": "admin",
            "pending": False,
            "invitation_id": None,
        },
    ]
    if extra_members:
        members.extend(extra_members)
    return {
        "has_family": has_family,
        "members": members if has_family else [],
        "member_count": sum(1 for m in members if not m["pending"]) if has_family else 0,
        "current_user_id": "owner-id",
        "is_admin": is_admin if has_family else False,
        "family_group_id": "fg-1" if has_family else None,
        "remaining_slots": remaining_slots if has_family else 0,
    }


def test_send_invite_fails_clearly_when_account_has_no_family_group():
    api = object.__new__(FamilyAPI)
    api.query_members = lambda: _admin_members_info(has_family=False)
    rpc_called = False

    def fail_rpc(*_args, **_kwargs):
        nonlocal rpc_called
        rpc_called = True
        return {"status_code": 200, "raw": "", "parsed": None}

    api._rpc = fail_rpc

    result = api.send_invite("memberuserb@gmail.com")
    assert result["success"] is False
    assert result["error_code"] == "no_family_group"
    assert "尚未在 Google 创建家庭组" in result["error"]
    assert rpc_called is False


def test_send_invite_auto_creates_family_when_enabled():
    api = object.__new__(FamilyAPI)
    state = {"created": False}

    def fake_query_members():
        return _admin_members_info(has_family=state["created"])

    def fake_create():
        state["created"] = True
        return True

    api.query_members = fake_query_members
    api.create_family = fake_create
    api._rpc = lambda rpc_id, *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": [None, [["inv-99"]]] if rpc_id == "xN05r" else [],
        "rpc_error": None,
    }

    result = api.send_invite("memberuserb@gmail.com", auto_create_family=True)
    assert result["success"] is True
    assert result["invitation_id"] == "inv-99"
    assert result["family_created"] is True


def test_send_invite_is_idempotent_for_existing_pending_gmail_dot_variant():
    api = object.__new__(FamilyAPI)
    api.query_members = lambda: _admin_members_info(
        extra_members=[{
            "name": "Pending User",
            "user_id": "u-2",
            "avatar_url": "",
            "email": "member.userb@gmail.com",
            "role": 3,
            "role_name": "pending",
            "pending": True,
            "invitation_id": "inv-existing",
        }],
    )

    result = api.send_invite("memberuserb@gmail.com")
    assert result["success"] is True
    assert result["already_pending"] is True
    assert result["invitation_id"] == "inv-existing"


def test_send_invite_surfaces_grpc_error_instead_of_generic_message():
    api = object.__new__(FamilyAPI)
    api.query_members = lambda: _admin_members_info()
    api._rpc = lambda rpc_id, *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
        "rpc_error": {"kind": "wrb.fr", "code": 9, "details": ["TARGET_IN_FAMILY"], "raw": [9]}
        if rpc_id == "xN05r"
        else None,
    }

    result = api.send_invite("memberuserb@gmail.com")
    assert result["success"] is False
    assert "gRPC 9" in result["error"]
    assert "TARGET_IN_FAMILY" in result["error"]
    assert "cookies 失效" not in result["error"]


def test_send_invite_raises_token_error_on_grpc_unauthenticated():
    api = object.__new__(FamilyAPI)
    api.query_members = lambda: _admin_members_info()
    api._rpc = lambda rpc_id, *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
        "rpc_error": {"kind": "wrb.fr", "code": 16, "details": [], "raw": [16]}
        if rpc_id == "xN05r"
        else None,
    }

    with pytest.raises(TokenError, match="登录状态已失效"):
        api.send_invite("memberuserb@gmail.com")


def test_send_invite_confirms_pending_invite_when_rpc_omits_invitation_id():
    api = object.__new__(FamilyAPI)
    calls = {"members": 0}

    def fake_query_members():
        calls["members"] += 1
        if calls["members"] == 1:
            return _admin_members_info()
        return _admin_members_info(
            extra_members=[{
                "name": "Target",
                "user_id": "u-6",
                "avatar_url": "",
                "email": "memberuserb@gmail.com",
                "role": 3,
                "role_name": "pending",
                "pending": True,
                "invitation_id": "inv-confirmed",
            }],
        )

    api.query_members = fake_query_members
    api._rpc = lambda *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
        "rpc_error": None,
    }

    result = api.send_invite("memberuserb@gmail.com")
    assert result["success"] is True
    assert result["invitation_id"] == "inv-confirmed"
    assert result["confirmed_via_members"] is True


def test_create_family_raises_descriptive_rpc_error_on_grpc_failure():
    api = object.__new__(FamilyAPI)
    api._rpc = lambda rpc_id, *_args, **_kwargs: {
        "status_code": 200,
        "raw": "",
        "parsed": None,
        "rpc_error": {"kind": "wrb.fr", "code": 9, "details": [], "raw": [9]}
        if rpc_id == "Wffnob"
        else None,
    }

    with pytest.raises(RPCError, match="gRPC 9"):
        api.create_family()


def test_create_family_extracts_non_ap_wffnob_token_from_parsed():
    api = object.__new__(FamilyAPI)
    sent_payloads: list[tuple[str, str]] = []

    def fake_rpc(rpc_id, payload, *_args, **_kwargs):
        sent_payloads.append((rpc_id, payload))
        if rpc_id == "Wffnob":
            return {
                "status_code": 200,
                "raw": "",
                "parsed": [None, "", "", "TEST_WFFNOB_TOKEN_SAMPLE_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ_END"],
                "rpc_error": None,
            }
        return {"status_code": 200, "raw": "", "parsed": [], "rpc_error": None}

    api._rpc = fake_rpc
    api.query_status = lambda: {"has_family": True, "remaining_slots": 5}

    assert api.create_family() is True
    c5gch_payload = dict(sent_payloads)["c5gch"]
    assert "TEST_WFFNOB_TOKEN_SAMPLE_0123456789_ABCDEFGHIJKLMNOPQRSTUVWXYZ_END" in c5gch_payload


def test_send_family_invite_sync_auto_creates_family_and_marks_extra(monkeypatch):
    from services.automation.core import family_ops

    monkeypatch.setattr(family_ops, "get_profile_id_from_page", lambda _page: 5)
    monkeypatch.setattr(family_ops.browser_manager, "get_cookies", lambda _pid: {"SID": "ok"})

    class FakeAPI:
        def __init__(self, _cookies):
            self.created = False

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def query_members(self):
            return _admin_members_info(has_family=self.created)

        def create_family(self):
            self.created = True
            return True

        def send_invite(self, email, *, members_info=None):
            assert members_info is not None and members_info["has_family"] is True
            return {"success": True, "invitation_id": "inv-auto-1"}

    monkeypatch.setattr(family_ops, "FamilyAPI", FakeAPI)

    res = family_ops.send_family_invite_sync(object(), "memberuserb@gmail.com")
    assert res.success is True
    assert res.extra["family_created"] is True
    assert res.extra["invitation_id"] == "inv-auto-1"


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


def test_family_api_requests_append_hl_en():
    requested: list[str] = []
    api = object.__new__(FamilyAPI)
    api._tokens = {}

    def fake_get(url: str):
        requested.append(url)
        if "/family/details" in url or "/family/join/t/" in url:
            return SimpleNamespace(
                url=url,
                text='var WIZ_global_data = {"SNlM0e":"at1","FdrFJe":"sid1","cfb2h":"bl1"};',
                raise_for_status=lambda: None,
            )
        if "/subscriptions" in url:
            return SimpleNamespace(
                url=url,
                text="<html>Google AI Ultra</html>",
                raise_for_status=lambda: None,
            )
        return SimpleNamespace(
            url=url,
            text='href="/family/join/t/tok123"',
            raise_for_status=lambda: None,
        )

    api.client = SimpleNamespace(get=fake_get)
    api.refresh_tokens()
    api.query_subscription()
    api._rpc = lambda *_args, **_kwargs: {"status_code": 200, "raw": "", "parsed": None}
    api.query_members = lambda: _members_info("member-id")
    api.accept_invite()

    assert requested == [
        "https://myaccount.google.com/family/details?hl=en",
        "https://myaccount.google.com/subscriptions?hl=en",
        "https://myaccount.google.com/family/pendinginvitations?hl=en",
        "https://myaccount.google.com/family/join/t/tok123?hl=en",
    ]


def test_accept_invite_distinguishes_vietnamese_region_mismatch():
    api = object.__new__(FamilyAPI)
    responses = iter([
        SimpleNamespace(
            url="https://myaccount.google.com/family/pendinginvitations?hl=en",
            text='href="/family/join/t/invite-token"',
        ),
        SimpleNamespace(
            url="https://myaccount.google.com/family/join/error/t/invite-token",
            text="Không thể tham gia nhóm gia đình. Có vẻ như bạn không ở cùng quốc gia với người đã mời bạn.",
            raise_for_status=lambda: None,
        ),
    ])
    api.client = SimpleNamespace(get=lambda _url: next(responses))

    with pytest.raises(FamilyRegionMismatchError, match="不在同一个国家/地区"):
        api.accept_invite()
