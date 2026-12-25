from __future__ import annotations

import ast
import asyncio
import inspect
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from services.automation import runners
from services.automation.core import home_address_ops as ops
from services.automation.runners import (
    run_change_payments_country,
    run_discover_family,
    run_enable_google_one_family_sharing,
)
from services.automation.types import AutomationResult, ErrorCode


class FakePage:
    def __init__(self, sid: str = "sid-alpha") -> None:
        self._cookies = [
            {"name": "SID", "value": sid, "domain": ".google.com"},
            {"name": "HSID", "value": "hsid-alpha", "domain": ".google.com"},
        ]
        self._run_cdp = True

    def set_sid(self, value: str) -> None:
        self._cookies[0]["value"] = value

    def cookies(self, all_domains: bool = False):
        return list(self._cookies)


@pytest.fixture(autouse=True)
def _clear_home_address_cache():
    ops.clear_home_address_session_cache()
    yield
    ops.clear_home_address_session_cache()


def test_not_set_session_is_reused_without_repeated_navigation(monkeypatch):
    page = FakePage()
    ensure_auth = MagicMock(return_value=None)
    open_info = MagicMock()
    wait_row = MagicMock(return_value=({"state": "not_set", "marker": ""}, None))
    monkeypatch.setattr(ops, "_ensure_authenticated", ensure_auth)
    monkeypatch.setattr(ops, "_open_personal_info", open_info)
    monkeypatch.setattr(ops, "_wait_home_address_row", wait_row)

    first = ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
    )
    second = ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
    )

    assert first is None
    assert second is None
    ensure_auth.assert_called_once()
    open_info.assert_called_once()
    wait_row.assert_called_once()


def test_gate_steps_do_not_collide_with_business_step_numbers(monkeypatch):
    page = FakePage()
    emitted: list[dict] = []
    monkeypatch.setattr(ops, "_ensure_authenticated", MagicMock(return_value=None))
    monkeypatch.setattr(ops, "_open_personal_info", MagicMock())
    monkeypatch.setattr(
        ops,
        "_wait_home_address_row",
        MagicMock(return_value=({"state": "not_set", "marker": ""}, None)),
    )

    assert ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
        on_step=emitted.append,
    ) is None

    assert emitted
    assert all("step" not in payload for payload in emitted)
    assert emitted[0]["name"] == "检查 Home address"
    assert emitted[0]["status"] == "running"
    assert emitted[-1]["status"] == "ok"


def test_existing_address_is_removed_then_freshly_verified(monkeypatch):
    page = FakePage()
    open_info = MagicMock()
    wait_row = MagicMock(
        side_effect=[
            ({"state": "set", "marker": "row-1"}, None),
            ({"state": "not_set", "marker": ""}, None),
        ]
    )
    remove_once = MagicMock(return_value=None)
    monkeypatch.setattr(ops, "_ensure_authenticated", MagicMock(return_value=None))
    monkeypatch.setattr(ops, "_open_personal_info", open_info)
    monkeypatch.setattr(ops, "_wait_home_address_row", wait_row)
    monkeypatch.setattr(ops, "_remove_home_address_once", remove_once)

    assert ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
    ) is None

    remove_once.assert_called_once()
    assert open_info.call_count == 2
    assert wait_row.call_count == 2


def test_removal_that_never_reaches_not_set_blocks_after_two_attempts(monkeypatch):
    page = FakePage()
    open_info = MagicMock()
    wait_row = MagicMock(return_value=({"state": "set", "marker": "row"}, None))
    remove_once = MagicMock(return_value=None)
    monkeypatch.setattr(ops, "_ensure_authenticated", MagicMock(return_value=None))
    monkeypatch.setattr(ops, "_open_personal_info", open_info)
    monkeypatch.setattr(ops, "_wait_home_address_row", wait_row)
    monkeypatch.setattr(ops, "_remove_home_address_once", remove_once)

    result = ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
    )

    assert result is not None
    assert result.success is False
    assert result.error_code == ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED
    assert result.step == "home_address_remove_not_verified"
    assert remove_once.call_count == 2
    # 第二次移除后仍必须重新打开页面复核，不能拿详情页表单状态当成功。
    assert open_info.call_count == 3
    assert wait_row.call_count == 3


def test_manual_login_challenge_blocks_before_personal_info_navigation(monkeypatch):
    page = FakePage()
    open_info = MagicMock()
    outcome = SimpleNamespace(
        success=False,
        reason="需要人工完成人机验证",
        error_code="manual_verification_required",
        needs_manual=True,
        url="https://accounts.google.com/v3/signin/challenge/recaptcha",
    )
    monkeypatch.setattr(ops, "login_with_detail", MagicMock(return_value=outcome))
    monkeypatch.setattr(ops, "_open_personal_info", open_info)

    result = ops.ensure_home_address_removed_sync(
        page,
        email="owner@example.com",
        password="pw",
    )

    assert result is not None
    assert result.success is False
    assert result.error_code == ErrorCode.MANUAL_VERIFICATION_REQUIRED
    assert result.extra["needs_manual"] is True
    open_info.assert_not_called()


def test_session_cache_is_invalidated_when_login_cookie_changes(monkeypatch):
    page = FakePage("sid-one")
    ensure_auth = MagicMock(return_value=None)
    open_info = MagicMock()
    monkeypatch.setattr(ops, "_ensure_authenticated", ensure_auth)
    monkeypatch.setattr(ops, "_open_personal_info", open_info)
    monkeypatch.setattr(
        ops,
        "_wait_home_address_row",
        MagicMock(return_value=({"state": "not_set", "marker": ""}, None)),
    )

    assert ops.ensure_home_address_removed_sync(page, email="owner@example.com") is None
    page.set_sid("sid-two")
    assert ops.ensure_home_address_removed_sync(page, email="owner@example.com") is None

    assert ensure_auth.call_count == 2
    assert open_info.call_count == 2


def test_session_cache_is_not_reused_for_a_different_account(monkeypatch):
    page = FakePage()
    ensure_auth = MagicMock(return_value=None)
    open_info = MagicMock()
    monkeypatch.setattr(ops, "_ensure_authenticated", ensure_auth)
    monkeypatch.setattr(ops, "_open_personal_info", open_info)
    monkeypatch.setattr(
        ops,
        "_wait_home_address_row",
        MagicMock(return_value=({"state": "not_set", "marker": ""}, None)),
    )

    assert ops.ensure_home_address_removed_sync(page, email="one@example.com") is None
    assert ops.ensure_home_address_removed_sync(page, email="two@example.com") is None

    assert ensure_auth.call_count == 2
    assert ensure_auth.call_args.args[0] is page


def test_identity_mismatch_never_reads_or_clicks_address_row(monkeypatch):
    page = FakePage()
    scan = MagicMock()
    monkeypatch.setattr(
        ops,
        "_page_text_snapshot",
        MagicMock(
            return_value=(
                "https://myaccount.google.com/personal-info?hl=en&dsh=sensitive-token",
                "<html>different-account@example.com</html>",
                "different-account@example.com\nHome address\nNot set",
            )
        ),
    )
    monkeypatch.setattr(ops, "_scan_home_address_row", scan)

    _, blocker = ops._wait_home_address_row(
        page,
        email="target@example.com",
        has_totp=False,
        tracker=ops.StepTracker("test"),
        timeout=0,
    )

    assert blocker is not None
    assert blocker.success is False
    assert blocker.step == "home_address_identity_not_confirmed"
    assert blocker.extra["current_url"] == "https://myaccount.google.com/personal-info"
    scan.assert_not_called()


def test_missing_target_account_blocks_before_login_attempt(monkeypatch):
    page = FakePage()
    ensure_auth = MagicMock()
    monkeypatch.setattr(ops, "_ensure_authenticated", ensure_auth)

    result = ops.ensure_home_address_removed_sync(page)

    assert result is not None
    assert result.success is False
    assert result.step == "home_address_account_unknown"
    ensure_auth.assert_not_called()


def test_home_address_labels_cover_common_google_languages():
    joined = " ".join(ops.HOME_ADDRESS_LABELS)
    for label in (
        "home address",
        "家庭住址",
        "住家地址",
        "自宅の住所",
        "집 주소",
        "adresse personnelle",
        "wohnadresse",
        "домашний адрес",
    ):
        assert label in joined


def test_current_authuser_is_preserved_for_multi_account_sessions(monkeypatch):
    page = FakePage()
    monkeypatch.setattr(
        ops,
        "_page_text_snapshot",
        MagicMock(
            return_value=(
                "https://myaccount.google.com/?hl=en&authuser=2",
                "",
                "",
            )
        ),
    )
    assert ops._current_authuser(page) == "2"

    monkeypatch.setattr(
        ops,
        "_page_text_snapshot",
        MagicMock(
            return_value=(
                "https://myaccount.google.com/u/3/security",
                "",
                "",
            )
        ),
    )
    assert ops._current_authuser(page) == "3"


def test_every_public_automation_runner_uses_the_home_address_guard():
    public_runners = (
        "run_auto_login",
        "run_create_family_group",
        "run_send_family_invite",
        "run_accept_family_invite",
        "run_remove_family_member",
        "run_leave_family_group",
        "run_oauth",
        "run_phone_verify",
        "run_change_payments_country",
        "run_close_payments_profile",
        "run_enable_google_one_family_sharing",
        "run_discover_family",
        "run_change_password",
        "run_rebind_totp",
        "run_signout_other_devices",
    )
    for name in public_runners:
        tree = ast.parse(inspect.getsource(getattr(runners, name)))
        calls = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "_run_guarded_sync"
        ]
        assert calls, f"{name} 没有经过 Home address 强制门禁"


def test_rest_discover_endpoint_uses_guarded_runner():
    from routers import automation as automation_router

    source = inspect.getsource(automation_router.discover_family)
    assert "run_discover_family(" in source
    assert "discover_family_by_cookies(" not in source


def test_payment_runner_does_not_execute_when_gate_fails(monkeypatch):
    page = FakePage()
    gate_result = AutomationResult(
        success=False,
        message="Home address 未能确认移除",
        step="home_address_remove_not_verified",
        error_code=ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED,
    )
    gate = MagicMock(return_value=gate_result)
    business = MagicMock()
    monkeypatch.setattr(runners.browser_manager, "get_page", MagicMock(return_value=page))
    monkeypatch.setattr(runners, "ensure_home_address_removed_sync", gate)
    monkeypatch.setattr(runners, "change_payments_country_sync", business)

    result = asyncio.run(
        run_change_payments_country(
            9,
            3,
            {"country": "US"},
            "current-pw",
            email="owner@example.com",
        )
    )

    assert result.success is False
    assert result.error_code == ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED
    gate.assert_called_once()
    business.assert_not_called()


def test_discover_gate_failure_is_returned_as_discover_result(monkeypatch):
    page = FakePage()
    gate_result = AutomationResult(
        success=False,
        message="Home address 未设置",
        step="home_address_identity_not_confirmed",
        error_code=ErrorCode.COOKIES_EXPIRED,
    )
    gate = MagicMock(return_value=gate_result)
    business = MagicMock()
    monkeypatch.setattr(runners, "ensure_home_address_removed_sync", gate)
    monkeypatch.setattr(runners, "discover_family_by_cookies", business)
    monkeypatch.setattr(
        runners,
        "_get_or_launch_page",
        AsyncMock(return_value=(page, 12)),
    )

    result = asyncio.run(
        run_discover_family(
            account_id=3,
            profile_id=None,
            email="owner@example.com",
            password="pw",
        )
    )

    assert result.success is False
    assert result.message == gate_result.message
    assert result.cookies_expired is True
    assert result.error_code == ErrorCode.COOKIES_EXPIRED
    assert result.extra == {}
    gate.assert_called_once()
    business.assert_not_called()


def test_google_one_sharing_blocks_before_http_path_runs(monkeypatch):
    page = FakePage()
    gate_result = AutomationResult(
        success=False,
        message="Home address 检测到地址但移除失败",
        step="home_address_remove_click_failed",
        error_code=ErrorCode.HOME_ADDRESS_PREFLIGHT_FAILED,
    )
    gate = MagicMock(return_value=gate_result)
    business = MagicMock()
    monkeypatch.setattr(runners, "ensure_home_address_removed_sync", gate)
    monkeypatch.setattr(
        runners,
        "enable_google_one_family_sharing_by_cookies",
        business,
    )
    monkeypatch.setattr(
        runners,
        "_get_or_launch_page",
        AsyncMock(return_value=(page, 12)),
    )

    result = asyncio.run(
        run_enable_google_one_family_sharing(
            account_id=3,
            profile_id=None,
            email="owner@example.com",
            password="pw",
        )
    )

    assert result.success is False
    assert result.step == "home_address_remove_click_failed"
    gate.assert_called_once()
    business.assert_not_called()
