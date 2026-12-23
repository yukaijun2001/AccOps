"""Google One 家庭共享（Share Google One with family）协议、执行层与路由测试。"""
from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from core.constants import (
    ACTION_FAMILY_SHARE_ONE,
    RPC_G1_QUERY_SETTINGS,
    RPC_G1_SET_FAMILY_SHARING,
)
from deps import create_access_token
from models.database import get_db
from models.orm import Account, Base, BrowserProfile
from routers import automation as automation_router
from routers import automation_ws
from services import google_one_api
from services.automation.core import google_one_ops
from services.automation.job_manager import automation_job_manager
from services.automation.types import AutomationResult, CancellationToken, ErrorCode
from services.google_one_api import (
    GoogleOneAPI,
    RPCError,
    TokenError,
    extract_google_one_tokens,
    parse_dom_family_sharing_state,
    parse_gnhh7e_family_sharing,
)


def _make_batchexecute_body(rpc_id: str, inner_payload: object) -> str:
    encoded_inner = json.dumps(inner_payload, separators=(",", ":"))
    envelope = json.dumps([["wrb.fr", rpc_id, encoded_inner, None, None, None, "generic"]])
    return f")]}}'\n\n{len(envelope)}\n{envelope}\n"


def _make_batchexecute_error_body(rpc_id: str, error_code: int = 7) -> str:
    envelope = json.dumps([["wrb.fr", rpc_id, None, None, None, [error_code], "generic"]])
    return f")]}}'\n\n{len(envelope)}\n{envelope}\n"


SAMPLE_SETTINGS_HTML = (
    '<html><script>window.WIZ_global_data = {'
    '"SNlM0e":"AT_TOKEN_123",'
    '"FdrFJe":"-987654321",'
    '"cfb2h":"boq_subscriptions_20261220",'
    '"thykhd":"AUDIT_TOK\\u003d\\u003d"'
    '};</script>'
    '<div jsname="RwD44b"><button type="button" role="switch" jsname="DMn7nd" '
    'jslog="70969; 6:1;" aria-checked="false" aria-label="Share Google One with family"></button></div>'
    '</html>'
)


def test_extract_tokens_and_dom_state():
    tokens = extract_google_one_tokens(SAMPLE_SETTINGS_HTML)
    assert tokens["at"] == "AT_TOKEN_123"
    assert tokens["f.sid"] == "-987654321"
    assert tokens["bl"] == "boq_subscriptions_20261220"
    assert tokens["thykhd"] == "AUDIT_TOK=="
    assert parse_dom_family_sharing_state(SAMPLE_SETTINGS_HTML) is False

    checked_html = SAMPLE_SETTINGS_HTML.replace('aria-checked="false"', 'aria-checked="true"')
    assert parse_dom_family_sharing_state(checked_html) is True
    assert parse_dom_family_sharing_state("<html>no switch</html>") is None


def test_family_ui_script_arguments_are_drissionpage_safe_json_strings():
    calls: list[tuple[str, tuple]] = []

    class _Page:
        def run_js(self, script: str, *args):
            calls.append((script, args))
            if "return {" in script:
                return {"found_switch": True}
            if "return label" in script or "return matched" in script:
                return "Share"
            return True

    page = _Page()
    assert google_one_ops._inspect_family_sharing_ui(page) == {"found_switch": True}
    assert google_one_ops._click_family_accordion(page) is True
    assert google_one_ops._click_share_switch(page) is True
    assert google_one_ops._click_confirm_dialog_if_present(page) == "Share"

    assert len(calls) == 4
    for script, args in calls:
        assert args
        assert all(isinstance(value, str) for value in args)
        assert all(isinstance(json.loads(value), list) for value in args)
        assert "JSON.parse(arguments[" in script


def test_parse_gnhh7e_family_sharing_variants():
    # 管理员 + 已开启 + 可开关 (code=2)
    enabled = parse_gnhh7e_family_sharing([None, [True, True, [1, 2], 3, [True, 2], None, True]])
    assert enabled == {
        "is_family_manager": True,
        "sharing_enabled": True,
        "sharing_available": True,
        "availability_code": 2,
        "has_family_section": True,
    }

    # 管理员 + 未开启 + 可开关
    disabled = parse_gnhh7e_family_sharing([None, [True, True, [1, 2], 3, [False, 2]]])
    assert disabled["is_family_manager"] is True
    assert disabled["sharing_enabled"] is False
    assert disabled["sharing_available"] is True

    # 非管理员
    member = parse_gnhh7e_family_sharing([None, [False, False, [], 0, [False, 1]]])
    assert member["is_family_manager"] is False
    assert member["sharing_available"] is False
    assert member["availability_code"] == 1

    # 无家庭组段 / 异常结构
    empty = parse_gnhh7e_family_sharing([None, None])
    assert empty["has_family_section"] is False
    assert parse_gnhh7e_family_sharing(None)["has_family_section"] is False

    # 真实账号没有可共享 Google One 会员时的返回：管理员字段是 None，
    # 不能因为 bool(None) == False 就判定“不是家庭管理员”。
    no_membership = parse_gnhh7e_family_sharing([
        None,
        [None, None, [2], 2, [None, 1]],
        [None, 2],
    ])
    assert no_membership["is_family_manager"] is None
    assert no_membership["has_family_section"] is False
    assert no_membership["sharing_enabled"] is False
    assert no_membership["sharing_available"] is False
    assert no_membership["availability_code"] == 1


def test_google_one_api_query_and_set_payload_and_verification(monkeypatch):
    calls: list[tuple[str, str, str]] = []
    sharing_state = {"enabled": False}

    def fake_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and "/settings" in url:
            calls.append(("GET", "/settings", ""))
            return httpx.Response(200, text=SAMPLE_SETTINGS_HTML)

        if request.method == "POST" and "batchexecute" in url:
            rpc_id = request.url.params.get("rpcids", "")
            form = parse_qs(request.content.decode("utf-8"))
            f_req = json.loads(form["f.req"][0])
            payload_str = f_req[0][0][1]
            calls.append(("POST", rpc_id, payload_str))

            if rpc_id == RPC_G1_QUERY_SETTINGS:
                body = _make_batchexecute_body(
                    RPC_G1_QUERY_SETTINGS,
                    [None, [True, True, [1, 2], 3, [sharing_state["enabled"], 2]]],
                )
                return httpx.Response(200, text=body)

            if rpc_id == RPC_G1_SET_FAMILY_SHARING:
                payload = json.loads(payload_str)
                assert payload == [True, [[None, 1]], [None, ["AUDIT_TOK=="], 1]]
                sharing_state["enabled"] = True
                body = _make_batchexecute_body(RPC_G1_SET_FAMILY_SHARING, [])
                return httpx.Response(200, text=body)

        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(fake_handler)
    real_client_cls = httpx.Client

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched_client)

    with GoogleOneAPI({"SID": "sid", "SAPISID": "sapisid"}) as api:
        before = api.query_family_sharing()
        assert before["is_family_manager"] is True
        assert before["sharing_enabled"] is False
        assert before["sharing_available"] is True
        assert before["dom_sharing_enabled"] is False

        after = api.set_family_sharing(True)
        assert after["success"] is True
        assert after["sharing_enabled"] is True

    rpc_sequence = [c[1] for c in calls]
    assert rpc_sequence == [
        "/settings",
        RPC_G1_QUERY_SETTINGS,
        RPC_G1_SET_FAMILY_SHARING,
        RPC_G1_QUERY_SETTINGS,
    ]


def test_google_one_api_missing_thykhd_and_rpc_error(monkeypatch):
    html_without_thykhd = (
        '<html><script>window.WIZ_global_data = {'
        '"SNlM0e":"AT_1","FdrFJe":"-1","cfb2h":"bl_1"'
        '};</script></html>'
    )

    def fake_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=html_without_thykhd)
        return httpx.Response(200, text=_make_batchexecute_error_body(RPC_G1_QUERY_SETTINGS, 7))

    transport = httpx.MockTransport(fake_handler)
    real_client_cls = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda *a, **kw: real_client_cls(*a, transport=transport, **kw))

    with GoogleOneAPI({"SID": "x"}) as api:
        with pytest.raises(TokenError, match="thykhd"):
            api.set_family_sharing(True)
        with pytest.raises(RPCError):
            api.query_family_sharing()


def test_google_one_api_polls_after_set_until_gnhh7e_state_is_consistent(monkeypatch):
    query_count = {"value": 0}
    sleeps: list[float] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and "/settings" in url:
            return httpx.Response(200, text=SAMPLE_SETTINGS_HTML)
        rpc_id = request.url.params.get("rpcids", "")
        if rpc_id == RPC_G1_SET_FAMILY_SHARING:
            return httpx.Response(
                200,
                text=_make_batchexecute_body(RPC_G1_SET_FAMILY_SHARING, []),
            )
        if rpc_id == RPC_G1_QUERY_SETTINGS:
            query_count["value"] += 1
            enabled = query_count["value"] >= 3
            return httpx.Response(
                200,
                text=_make_batchexecute_body(
                    RPC_G1_QUERY_SETTINGS,
                    [None, [True, True, [1, 2], 3, [enabled, 2]]],
                ),
            )
        return httpx.Response(404, text="not found")

    transport = httpx.MockTransport(fake_handler)
    real_client_cls = httpx.Client

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return real_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched_client)
    monkeypatch.setattr(google_one_api.time, "sleep", lambda seconds: sleeps.append(seconds))

    with GoogleOneAPI({"SID": "sid"}) as api:
        result = api.set_family_sharing(True)

    assert result["success"] is True
    assert result["sharing_enabled"] is True
    assert query_count["value"] == 3
    assert sleeps == [0.8, 0.8]


class _FakeGoogleOneAPI:
    def __init__(self, query_result, set_result=None, raise_on_init=None, raise_on_set=None):
        self._query_result = query_result
        self._set_result = set_result
        self._raise_on_init = raise_on_init
        self._raise_on_set = raise_on_set
        self.set_called = False

    def __enter__(self):
        if self._raise_on_init:
            raise self._raise_on_init
        return self

    def __exit__(self, *args):
        return None

    def query_family_sharing(self):
        return dict(self._query_result)

    def set_family_sharing(self, enabled: bool = True):
        self.set_called = True
        if self._raise_on_set:
            raise self._raise_on_set
        return dict(self._set_result)


def test_ops_rpc_already_enabled_is_idempotent(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": True,
            "sharing_enabled": True,
            "sharing_available": True,
            "availability_code": 2,
            "has_family_section": True,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=12,
        saved_cookies_json=json.dumps({"SID": "abc"}),
    )
    assert res.success is True
    assert res.extra["already_enabled"] is True
    assert res.extra["sharing_enabled"] is True
    assert res.extra["method"] == "rpc"
    assert fake_api.set_called is False


def test_ops_rpc_enables_sharing_for_manager(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": True,
            "sharing_enabled": False,
            "sharing_available": True,
            "availability_code": 2,
            "has_family_section": True,
        },
        set_result={
            "success": True,
            "is_family_manager": True,
            "sharing_enabled": True,
            "sharing_available": True,
            "availability_code": 2,
            "has_family_section": True,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=10,
        saved_cookies_json=json.dumps({"SID": "abc"}),
    )
    assert res.success is True
    assert res.extra["already_enabled"] is False
    assert res.extra["sharing_enabled"] is True
    assert res.extra["method"] == "rpc"
    assert fake_api.set_called is True


def test_ops_rpc_rejects_non_manager(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": False,
            "sharing_enabled": False,
            "sharing_available": False,
            "availability_code": 1,
            "has_family_section": True,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)
    monkeypatch.setattr(
        google_one_ops,
        "_query_family_membership",
        lambda cookies: {
            "has_family": True,
            "is_admin": False,
            "members": [],
        },
    )

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=11,
        saved_cookies_json=json.dumps({"SID": "abc"}),
    )
    assert res.success is False
    assert res.step == "not_manager"
    assert fake_api.set_called is False


def test_ops_none_manager_uses_family_rpc_and_reports_missing_google_one_subscription(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": None,
            "sharing_enabled": False,
            "sharing_available": False,
            "availability_code": 1,
            "has_family_section": False,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)
    monkeypatch.setattr(
        google_one_ops,
        "_query_family_membership",
        lambda cookies: {
            "has_family": True,
            "is_admin": True,
            "members": [],
            "remaining_slots": 5,
        },
    )

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=15,
        saved_cookies_json=json.dumps({"SID": "abc"}),
    )

    assert res.success is False
    assert res.step == "no_google_one_subscription"
    assert res.error_code == ErrorCode.NO_GOOGLE_ONE_SUBSCRIPTION
    assert res.extra["is_family_manager"] is True
    assert res.extra["has_google_one_subscription"] is False
    assert "未检测到有效的 Google One 订阅" in res.message
    assert "尚未创建" not in res.message
    assert fake_api.set_called is False


def test_ops_rechecks_google_one_in_running_browser_before_reporting_no_subscription(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": True,
            "sharing_enabled": False,
            "sharing_available": False,
            "availability_code": 1,
            "has_family_section": False,
            "dom_sharing_enabled": None,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)

    captured: dict = {}

    def fake_browser_refresh(page, tracker, **kwargs):
        captured["page"] = page
        captured.update(kwargs)
        return AutomationResult(True, "页面复核后已开启")

    monkeypatch.setattr(
        google_one_ops,
        "_enable_family_sharing_via_browser",
        fake_browser_refresh,
    )
    browser_page = object()

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=16,
        saved_cookies_json=json.dumps({"SID": "abc"}),
        page=browser_page,
    )

    assert res.success is True
    assert captured["page"] is browser_page
    assert captured["family_admin_verified"] is True
    assert fake_api.set_called is False


def test_ops_no_family_group_has_distinct_reason(monkeypatch):
    fake_api = _FakeGoogleOneAPI(
        query_result={
            "is_family_manager": None,
            "sharing_enabled": False,
            "sharing_available": False,
            "availability_code": 1,
            "has_family_section": False,
        },
    )
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)
    monkeypatch.setattr(
        google_one_ops,
        "_query_family_membership",
        lambda cookies: {"has_family": False, "is_admin": False, "members": []},
    )

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=16,
        saved_cookies_json=json.dumps({"SID": "abc"}),
    )

    assert res.success is False
    assert res.step == "no_family_group"
    assert "尚未创建 Google 家庭组" in res.message


def test_ops_expired_cookies_without_browser_returns_error_code(monkeypatch):
    fake_api = _FakeGoogleOneAPI(query_result={}, raise_on_init=TokenError("会话失效"))
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: False)

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=10,
        saved_cookies_json=json.dumps({"SID": "expired"}),
    )
    assert res.success is False
    assert res.error_code == ErrorCode.COOKIES_EXPIRED

    # 无任何 cookies 且无运行浏览器
    res_empty = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=10,
        saved_cookies_json="",
    )
    assert res_empty.success is False
    assert res_empty.error_code == ErrorCode.COOKIES_EXPIRED


def test_ops_browser_fallback_with_relogin_expand_and_confirm(monkeypatch):
    fake_api = _FakeGoogleOneAPI(query_result={}, raise_on_init=TokenError("missing thykhd"))
    monkeypatch.setattr(google_one_ops, "GoogleOneAPI", lambda cookies: fake_api)
    monkeypatch.setattr(google_one_ops.browser_manager, "is_running", lambda pid: True)
    monkeypatch.setattr(google_one_ops.browser_manager, "get_cookies", lambda pid: {"SID": "stale"})
    fake_page = SimpleNamespace(url="https://accounts.google.com/v3/signin")
    monkeypatch.setattr(google_one_ops.browser_manager, "get_page", lambda pid: fake_page)

    nav_urls: list[str] = []

    def fake_navigate(page, url, **kwargs):
        nav_urls.append(url)
        if len(nav_urls) == 1:
            page.url = "https://accounts.google.com/v3/signin?continue=one.google.com"
        else:
            page.url = "https://one.google.com/settings?expand=family&hl=en"
        return True

    monkeypatch.setattr(google_one_ops, "safe_navigate", fake_navigate)
    monkeypatch.setattr(google_one_ops, "wait_page_stable", lambda page, timeout=5: True)
    monkeypatch.setattr(google_one_ops.time, "sleep", lambda s: None)

    login_called = {"count": 0}

    def fake_login(page, email, password, totp, recovery, on_step=None, cancel_token=None):
        login_called["count"] += 1
        return SimpleNamespace(success=True, reason="", step="done", needs_manual=False, url="", error_code="")

    monkeypatch.setattr(google_one_ops, "login_with_detail", fake_login)

    ui_states = iter([
        {
            "found_accordion": True,
            "accordion_expanded": False,
            "found_switch": True,
            "switch_visible": False,
            "checked": False,
            "disabled": False,
        },
        {
            "found_accordion": True,
            "accordion_expanded": True,
            "found_switch": True,
            "switch_visible": True,
            "checked": False,
            "disabled": False,
        },
        {
            "found_accordion": True,
            "accordion_expanded": True,
            "found_switch": True,
            "switch_visible": True,
            "checked": True,
            "disabled": False,
        },
        {
            "found_accordion": True,
            "accordion_expanded": True,
            "found_switch": True,
            "switch_visible": True,
            "checked": True,
            "disabled": False,
        },
    ])
    monkeypatch.setattr(google_one_ops, "_inspect_family_sharing_ui", lambda page: next(ui_states))

    expanded = {"called": False}
    switched = {"called": False}
    monkeypatch.setattr(
        google_one_ops,
        "_click_family_accordion",
        lambda page: expanded.__setitem__("called", True) or True,
    )
    monkeypatch.setattr(
        google_one_ops,
        "_click_share_switch",
        lambda page: switched.__setitem__("called", True) or True,
    )
    monkeypatch.setattr(google_one_ops, "_click_confirm_dialog_if_present", lambda page: "share")

    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=12,
        saved_cookies_json="",
        profile_id=7,
        email="owner@gmail.com",
        password="pw",
    )
    assert res.success is True
    assert res.extra["method"] == "browser"
    assert res.extra["already_enabled"] is False
    assert res.extra["sharing_enabled"] is True
    assert login_called["count"] == 1
    assert expanded["called"] is True
    assert switched["called"] is True
    assert len(nav_urls) == 2


def test_ops_respects_cancellation_token():
    token = CancellationToken()
    token.cancel()
    res = google_one_ops.enable_google_one_family_sharing_by_cookies(
        account_id=12,
        saved_cookies_json=json.dumps({"SID": "abc"}),
        cancel_token=token,
    )
    assert res.success is False
    assert res.error_code == ErrorCode.CANCELLED


@pytest.fixture
def route_env(monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

    @contextmanager
    def fake_get_db_session():
        db = SessionLocal()
        try:
            yield db
            db.commit()
        except Exception:
            db.rollback()
            raise
        finally:
            db.close()

    monkeypatch.setattr(automation_ws, "get_db_session", fake_get_db_session)
    automation_job_manager.clear()

    app = FastAPI()
    app.include_router(automation_router.router, prefix="/api/v1")
    app.include_router(automation_ws.ws_router, prefix="/api/v1")

    def override_get_db():
        db = SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    token = create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {token}"}

    with SessionLocal() as db:
        acc = Account(
            email="manager@gmail.com",
            password="secret",
            cookies_json=json.dumps({"SID": "saved-sid"}),
        )
        db.add(acc)
        db.commit()
        db.refresh(acc)
        profile = BrowserProfile(account_id=acc.id, name="manager")
        db.add(profile)
        db.commit()
        db.refresh(profile)
        account_id = acc.id
        profile_id = profile.id

    yield app, headers, token, account_id, profile_id
    automation_job_manager.clear()
    engine.dispose()


def test_rest_and_ws_share_google_one_routes(route_env, monkeypatch):
    app, headers, token, account_id, profile_id = route_env
    saved_cookie_calls: list[tuple[int, int]] = []

    async def fake_runner(
        account_id,
        saved_cookies_json="",
        profile_id=None,
        email="",
        password="",
        totp_secret="",
        recovery_email="",
        on_step=None,
        cancel_token=None,
    ):
        assert json.loads(saved_cookies_json) == {"SID": "saved-sid"}
        if on_step:
            on_step({"type": "step", "step": 1, "name": "查询状态", "status": "ok", "message": "已开启"})
        return AutomationResult(
            success=True,
            message="Google One 家庭共享已开启，无需重复操作",
            extra={"already_enabled": True, "sharing_enabled": True, "method": "rpc"},
        )

    monkeypatch.setattr(automation_router, "run_enable_google_one_family_sharing", fake_runner)
    monkeypatch.setattr(automation_ws, "run_enable_google_one_family_sharing", fake_runner)
    monkeypatch.setattr(automation_router.browser_manager, "is_running", lambda pid: False)
    monkeypatch.setattr(automation_ws.browser_manager, "is_running", lambda pid: False)
    monkeypatch.setattr(
        automation_router,
        "save_browser_cookies",
        lambda aid, pid: saved_cookie_calls.append((aid, pid)),
    )
    monkeypatch.setattr(
        automation_ws,
        "save_browser_cookies",
        lambda aid, pid: saved_cookie_calls.append((aid, pid)),
    )

    with TestClient(app) as client:
        # REST 404
        resp_404 = client.post(
            "/api/v1/automation/family/share-google-one",
            json={"account_id": 99999},
            headers=headers,
        )
        assert resp_404.status_code == 404

        # REST 200（无运行浏览器时同样可用，不误触发 save_browser_cookies）
        resp = client.post(
            "/api/v1/automation/family/share-google-one",
            json={"account_id": account_id},
            headers=headers,
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["success"] is True
        assert body["extra"]["already_enabled"] is True
        assert saved_cookie_calls == []

        # WS 实时步骤 + 结果（浏览器未启动时也能走纯 HTTP）
        with client.websocket_connect(f"/api/v1/ws/automation?token={token}") as ws:
            ws.send_json({"action": ACTION_FAMILY_SHARE_ONE, "account_id": account_id})
            events = []
            while True:
                msg = ws.receive_json()
                events.append(msg)
                if msg.get("type") in ("result", "error"):
                    break
            assert any(e.get("type") == "step" for e in events)
            final = events[-1]
            assert final["type"] == "result"
            assert final["success"] is True
            assert final["extra"]["sharing_enabled"] is True

        # 浏览器运行时成功后自动刷新保存 cookies
        monkeypatch.setattr(automation_router.browser_manager, "is_running", lambda pid: pid == profile_id)
        resp2 = client.post(
            "/api/v1/automation/family/share-google-one",
            json={"account_id": account_id},
            headers=headers,
        )
        assert resp2.status_code == 200
        assert saved_cookie_calls == [(account_id, profile_id)]
