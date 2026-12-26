"""Google 废弃号识别、自动标记与立即停止行为测试。"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from models.orm import Account
from services.account import AccountService
from services.account_abandoned import (
    ABANDONED_STOP_MESSAGE,
    is_google_account_abandoned,
)
from services.automation import runners
from services.automation.core import payments_ops
from services.automation.types import AutomationResult, ErrorCode

REJECTED_URL = (
    "https://accounts.google.com/v3/signin/rejected"
    "?hl=en&continue=https%3A%2F%2Fmyaccount.google.com%2F"
)


@pytest.mark.parametrize(
    ("url", "text", "expected"),
    [
        (REJECTED_URL, "", True),
        ("https://accounts.google.com/signin/rejected", "", True),
        (
            "https://accounts.google.com/v3/signin/identifier",
            "We couldn’t verify it’s you",
            True,
        ),
        (
            "https://accounts.google.com/v3/signin/challenge/recaptcha",
            "Verify it's you Confirm you’re not a robot",
            False,
        ),
        (
            "https://accounts.google.com/v3/signin/deniedsigninrejected",
            "Couldn't sign you in This browser or app may not be secure",
            False,
        ),
        (
            "https://example.com/?continue=https://accounts.google.com/v3/signin/rejected",
            "",
            False,
        ),
    ],
)
def test_exact_google_abandoned_detection(url, text, expected):
    assert is_google_account_abandoned(url, text=text) is expected


def test_login_diagnosis_prioritizes_abandoned_over_captcha():
    from services import browser

    outcome = browser.diagnose_google_login_state(
        REJECTED_URL,
        "<script>google.com/recaptcha/enterprise/anchor</script>",
        "We couldn’t verify it’s you",
    )

    assert outcome is not None
    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False
    assert outcome.reason == ABANDONED_STOP_MESSAGE
    assert "continue=" not in outcome.url


def test_login_stops_immediately_without_navigating_away(monkeypatch):
    from services import browser

    navigate = MagicMock()
    monkeypatch.setattr(
        browser,
        "_page_text_snapshot",
        lambda _page: (REJECTED_URL, "", "We couldn’t verify it’s you"),
    )
    monkeypatch.setattr(browser, "safe_navigate", navigate)

    outcome = browser.login_with_detail(object(), "owner@example.com", "pw")

    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False
    navigate.assert_not_called()


def test_page_inspector_marks_abandoned_without_manual_resume():
    from services.page_inspector import PageTabSnapshot, classify_browser_tabs, classify_tab_state

    tab = PageTabSnapshot(tab_id="1", url=REJECTED_URL, title="Sign in - Google Accounts")
    classified = classify_tab_state(tab, last_action="login")
    state = classify_browser_tabs([tab], last_action="login")

    assert classified.stage == "abandoned"
    assert classified.needs_manual is False
    assert classified.can_auto_resume is False
    assert state.stage == "abandoned"
    assert state.needs_manual is False
    assert state.can_auto_resume is False
    assert state.recommended_action is None


def test_account_service_marks_and_restores_abandoned(db_session):
    account = Account(email="owner@example.com", password="pw")
    db_session.add(account)
    db_session.commit()
    service = AccountService(db_session)

    assert service.mark_abandoned(account.id) is True
    db_session.refresh(account)
    assert account.status == "abandoned"

    assert service.clear_status(account.id) is True
    db_session.refresh(account)
    assert account.status is None


def test_runner_blocks_already_abandoned_account_before_home_address(monkeypatch):
    page = MagicMock()
    gate = MagicMock()
    mark = MagicMock()
    monkeypatch.setattr(runners.browser_manager, "get_page", lambda _profile_id: page)
    monkeypatch.setattr(runners, "is_account_abandoned_by_profile", lambda _profile_id: True)
    monkeypatch.setattr(runners, "mark_account_abandoned_by_profile", mark)
    monkeypatch.setattr(runners, "ensure_home_address_removed_sync", gate)

    result = asyncio.run(runners.run_auto_login(9, "owner@example.com", "pw"))

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False
    gate.assert_not_called()
    mark.assert_not_called()


def test_runner_marks_result_and_removes_manual_handoff(monkeypatch):
    page = MagicMock()
    mark = MagicMock()
    monkeypatch.setattr(runners.browser_manager, "get_page", lambda _profile_id: page)
    monkeypatch.setattr(runners, "is_account_abandoned_by_profile", lambda _profile_id: False)
    monkeypatch.setattr(runners, "mark_account_abandoned_by_profile", mark)
    monkeypatch.setattr(runners, "ensure_home_address_removed_sync", lambda *a, **k: None)
    monkeypatch.setattr(
        runners,
        "auto_login_sync",
        lambda *a, **k: AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": True, "resume_action": "login"},
        ),
    )

    result = asyncio.run(runners.run_auto_login(9, "owner@example.com", "pw"))

    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra == {"needs_manual": False}
    mark.assert_called_once_with(9)


def test_payments_reauth_blocker_detects_abandoned(monkeypatch):
    class Surface:
        url = REJECTED_URL

        def run_js(self, _script):
            return "We couldn’t verify it’s you"

    surface = Surface()
    monkeypatch.setattr(payments_ops, "_surfaces", lambda _page: [surface])
    monkeypatch.setattr(payments_ops, "_bring_auth_tab_to_front", lambda *args: None)

    blocker = payments_ops._detect_reauth_blocker(object())

    assert blocker == ("abandoned", ABANDONED_STOP_MESSAGE)


def test_close_payments_profile_stops_without_manual_resume(monkeypatch):
    monkeypatch.setattr(payments_ops, "_raise_if_google_account_abandoned", lambda _page: None)
    monkeypatch.setattr(
        payments_ops,
        "_detect_active_close_profile_context",
        lambda _page: "popup_reauth",
    )
    monkeypatch.setattr(
        payments_ops,
        "_detect_reauth_blocker",
        lambda *args, **kwargs: ("abandoned", ABANDONED_STOP_MESSAGE),
    )
    monkeypatch.setattr(payments_ops, "_first_auth_display_url", lambda _page: REJECTED_URL)
    monkeypatch.setattr(
        payments_ops,
        "_settings_snapshot_for",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must stop immediately")),
    )

    result = payments_ops.close_payments_profile_sync(object(), "pw")

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False
    assert "resume_action" not in result.extra


def test_oauth_stops_immediately_on_abandoned_page(monkeypatch):
    from services import oauth

    monkeypatch.setattr(oauth, "safe_url", lambda _page: REJECTED_URL)

    result = oauth.oauth_sync(object())

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False


def test_oauth_selection_without_authenticator_is_abandoned(monkeypatch):
    from services import oauth, runtime_config

    urls = iter(
        [
            "https://accounts.google.com/v3/signin/identifier",
            "https://accounts.google.com/v3/signin/challenge/selection?TL=no2fa",
        ]
    )
    page = MagicMock()

    monkeypatch.setattr(runtime_config, "get_bool", lambda _key: False)
    monkeypatch.setattr(oauth, "safe_url", lambda _page: next(urls))
    monkeypatch.setattr(oauth, "build_auth_url", lambda _state: "https://example.test/auth")
    monkeypatch.setattr(oauth, "safe_navigate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(oauth, "selection_without_authenticator", lambda *_args, **_kwargs: True)

    result = oauth.oauth_sync(page)

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False


@pytest.mark.parametrize("totp_secret", ["SECRET", ""])
def test_payments_auth_selection_without_authenticator_is_not_swallowed(
    monkeypatch,
    totp_secret,
):
    surface = SimpleNamespace(
        url="https://accounts.google.com/v3/signin/challenge/selection?TL=no2fa",
        run_js=lambda script: "complete" if "readyState" in script else "Use your passkey",
    )
    monkeypatch.setattr(payments_ops, "selection_without_authenticator", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(
        payments_ops,
        "switch_challenge_to_totp",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must not try to switch after confirming no Authenticator")
        ),
    )

    with pytest.raises(payments_ops.PaymentsAccountAbandonedError):
        payments_ops._enter_auth_if_present_with_context(surface, "pw", totp_secret)


@pytest.mark.parametrize("mode", ["remove", "leave"])
def test_family_reauth_abandoned_signal_becomes_account_abandoned(monkeypatch, mode):
    from services.account_abandoned import GoogleAccountAbandonedError
    from services.automation.core import family_ops

    class FakeAPI:
        client = SimpleNamespace(cookies=None)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def query_members(self):
            if mode == "remove":
                return {
                    "has_family": True,
                    "members": [
                        {
                            "email": "member@example.com",
                            "name": "Member",
                            "user_id": "member-1",
                        }
                    ],
                }
            return {"has_family": True, "is_admin": False}

    monkeypatch.setattr(family_ops.browser_manager, "get_cookies", lambda _profile_id: {})
    monkeypatch.setattr(family_ops, "get_profile_id_from_page", lambda _page: 1)
    monkeypatch.setattr(family_ops, "FamilyAPI", lambda _cookies: FakeAPI())
    monkeypatch.setattr(
        family_ops,
        "get_rapt_sync",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(GoogleAccountAbandonedError()),
    )

    if mode == "remove":
        result = family_ops.remove_family_member_sync(
            object(),
            "member@example.com",
            "pw",
            "SECRET",
        )
    else:
        result = family_ops.leave_family_group_sync(object(), "pw", "SECRET")

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False


def test_password_batch_skips_account_already_marked_abandoned(monkeypatch):
    from services.automation import password_batch as batch_mod

    account = SimpleNamespace(
        id=7,
        email="owner@example.com",
        status="abandoned",
        password="pw",
        totp_secret="",
        recovery_email="",
    )

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def first(self):
            return account

    @contextmanager
    def fake_db():
        yield SimpleNamespace(query=lambda _model: Query())

    monkeypatch.setattr(batch_mod, "get_db_session", fake_db)
    monkeypatch.setattr(
        batch_mod,
        "ensure_account_browser_profile",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("must not launch browser")),
    )
    manager = batch_mod.PasswordBatchManager()
    item = batch_mod.PasswordBatchItem(account_id=7, email=account.email)
    batch = batch_mod.PasswordBatchJob(
        batch_id="batch",
        mode="random_each",
        password_length=12,
        shared_password="",
        auto_close_browser=True,
        items=[item],
    )

    asyncio.run(manager._run_single_item(batch, item))

    assert item.status == "skipped"
    assert item.error_code == ErrorCode.ACCOUNT_ABANDONED.value
    assert item.needs_manual is False
    assert batch.to_snapshot()["skipped_count"] == 1


def test_login_detects_abandoned_page_after_myaccount_redirect(monkeypatch):
    from services import browser

    navigations = []
    monkeypatch.setattr(browser, "_page_text_snapshot", lambda _page: ("https://example.com/", "", ""))
    monkeypatch.setattr(browser, "_wait_for_login_success", lambda *args, **kwargs: False)
    monkeypatch.setattr(
        browser,
        "safe_navigate",
        lambda _page, url, **kwargs: navigations.append(url),
    )
    monkeypatch.setattr(
        browser,
        "_wait_for_myaccount_identity",
        lambda *args, **kwargs: (
            REJECTED_URL,
            "We couldn’t verify it’s you",
        ),
    )

    outcome = browser.login_with_detail(object(), "owner@example.com", "pw")

    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False
    assert len(navigations) == 1
    assert navigations[0].startswith("https://myaccount.google.com/")


def test_login_captcha_failure_cannot_mask_new_abandoned_page(monkeypatch):
    from services import browser

    captcha_url = "https://accounts.google.com/v3/signin/challenge/recaptcha"
    snapshots = [
        (captcha_url, "", "Confirm you’re not a robot"),
        (REJECTED_URL, "", "We couldn’t verify it’s you"),
    ]
    monkeypatch.setattr(
        browser,
        "_page_text_snapshot",
        lambda _page: snapshots.pop(0) if snapshots else (
            REJECTED_URL,
            "",
            "We couldn’t verify it’s you",
        ),
    )
    monkeypatch.setattr(browser, "_wait_for_login_success", lambda *args, **kwargs: False)
    monkeypatch.setattr(browser, "solve_recaptcha_if_enabled", lambda *args, **kwargs: False)

    outcome = browser.login_with_detail(object(), "owner@example.com", "pw")

    assert outcome.error_code == "account_abandoned"
    assert outcome.needs_manual is False


def test_same_account_sub_operation_batch_stops_after_abandoned(monkeypatch):
    from routers import automation_ws as automation_ws_mod
    from services.automation.types import CancellationToken

    class Sink:
        def __init__(self):
            self.messages = []

        async def send_json(self, payload):
            self.messages.append(payload)

    async def immediate_drain(_sink, _queue, task, _token):
        await task
        return True

    async def task_factory(item, _on_step):
        if item == "abandoned@example.com":
            return AutomationResult(
                False,
                ABANDONED_STOP_MESSAGE,
                error_code=ErrorCode.ACCOUNT_ABANDONED,
                extra={"needs_manual": True, "resume_action": "login"},
            )
        return AutomationResult(True, "ok")

    monkeypatch.setattr(automation_ws_mod, "drain_task_queue", immediate_drain)
    sink = Sink()
    successes = []
    failures = []
    completed = asyncio.run(
        automation_ws_mod._run_batch_operation(
            sink,
            __import__("queue").Queue(),
            ["abandoned@example.com", "healthy@example.com"],
            "测试操作",
            "批量测试",
            task_factory,
            CancellationToken(),
            on_success=lambda item, _result: successes.append(item),
            on_failure=lambda item, _result: failures.append(item),
        )
    )

    assert completed is True
    assert successes == []
    assert failures == []
    result = sink.messages[-1]
    assert result["success"] is False
    assert result["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    assert "abandoned@example.com" in result["message"]
    assert "剩余 1 项" in result["message"]
    assert result["extra"] == {"needs_manual": False}


def test_password_batch_abandoned_result_skips_without_saving(monkeypatch):
    from services.automation import password_batch as batch_mod
    from services.automation.job_manager import automation_job_manager

    account = SimpleNamespace(
        id=8,
        email="owner@example.com",
        status="",
        password="enc",
        totp_secret="",
        recovery_email="",
    )

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return [account]

        def first(self):
            return account

    @contextmanager
    def fake_db():
        yield SimpleNamespace(query=lambda _model: Query())

    class BrowserManager:
        def __init__(self):
            self.running = set()
            self.stopped = []

        def _get_max_concurrent_browsers(self):
            return 1

        def is_running(self, profile_id):
            return profile_id in self.running

        async def launch(self, profile, **_kwargs):
            self.running.add(profile.id)

        async def stop(self, profile_id, **_kwargs):
            self.running.discard(profile_id)
            self.stopped.append(profile_id)

        def acquire_activity(self, *_args, **_kwargs):
            return True

        def release_activity(self, *_args, **_kwargs):
            return None

    fake_bm = BrowserManager()
    updates = []
    saved_cookies = []
    marked = []

    async def fake_run(*args, **kwargs):
        return AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": True, "resume_action": "change-password"},
        )

    monkeypatch.setattr(batch_mod, "get_db_session", fake_db)
    monkeypatch.setattr(batch_mod, "browser_manager", fake_bm)
    monkeypatch.setattr(batch_mod, "decrypt_field", lambda value: "pw" if value else "")
    monkeypatch.setattr(
        batch_mod,
        "ensure_account_browser_profile",
        lambda account_id: (SimpleNamespace(id=108, account=account), False),
    )
    monkeypatch.setattr(batch_mod, "run_change_password", fake_run)
    monkeypatch.setattr(
        batch_mod,
        "update_account_fields",
        lambda *args, **kwargs: updates.append((args, kwargs)),
    )
    monkeypatch.setattr(
        batch_mod,
        "save_browser_cookies",
        lambda *args, **kwargs: saved_cookies.append((args, kwargs)),
    )
    monkeypatch.setattr(
        batch_mod,
        "mark_account_abandoned",
        lambda account_id: marked.append(account_id),
    )

    automation_job_manager.clear()
    manager = batch_mod.PasswordBatchManager()

    async def run():
        batch = manager.start_batch(
            account_ids=[8],
            mode="random_each",
            length=12,
            auto_close_browser=True,
        )
        await batch._task
        return batch.to_snapshot()

    snapshot = asyncio.run(run())

    assert snapshot["status"] == "failed"
    assert snapshot["skipped_count"] == 1
    item = snapshot["items"][0]
    assert item["status"] == "skipped"
    assert item["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    assert item["needs_manual"] is False
    assert marked == [8]
    assert updates == []
    assert saved_cookies == []
    assert fake_bm.stopped == [108]
    automation_job_manager.clear()


def test_device_signout_batch_abandoned_result_skips_without_saving(monkeypatch):
    from services.automation import device_signout_batch as batch_mod
    from services.automation.job_manager import automation_job_manager

    account = SimpleNamespace(
        id=9,
        email="owner@example.com",
        status="",
        password="enc",
        totp_secret="",
        recovery_email="",
    )

    class Query:
        def filter(self, *args, **kwargs):
            return self

        def all(self):
            return [account]

        def first(self):
            return account

    @contextmanager
    def fake_db():
        yield SimpleNamespace(query=lambda _model: Query())

    class BrowserManager:
        def __init__(self):
            self.running = set()
            self.stopped = []

        def _get_max_concurrent_browsers(self):
            return 1

        def is_running(self, profile_id):
            return profile_id in self.running

        async def launch(self, profile, **_kwargs):
            self.running.add(profile.id)

        async def stop(self, profile_id, **_kwargs):
            self.running.discard(profile_id)
            self.stopped.append(profile_id)

        def acquire_activity(self, *_args, **_kwargs):
            return True

        def release_activity(self, *_args, **_kwargs):
            return None

    fake_bm = BrowserManager()
    saved_cookies = []
    marked = []

    async def fake_run(*args, **kwargs):
        return AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": True, "resume_action": "signout-others"},
        )

    monkeypatch.setattr(batch_mod, "get_db_session", fake_db)
    monkeypatch.setattr(batch_mod, "browser_manager", fake_bm)
    monkeypatch.setattr(batch_mod, "decrypt_field", lambda value: "pw" if value else "")
    monkeypatch.setattr(
        batch_mod,
        "ensure_account_browser_profile",
        lambda account_id: (SimpleNamespace(id=109, account=account), False),
    )
    monkeypatch.setattr(batch_mod, "run_signout_other_devices", fake_run)
    monkeypatch.setattr(
        batch_mod,
        "save_browser_cookies",
        lambda *args, **kwargs: saved_cookies.append((args, kwargs)),
    )
    monkeypatch.setattr(
        batch_mod,
        "mark_account_abandoned",
        lambda account_id: marked.append(account_id),
    )

    automation_job_manager.clear()
    manager = batch_mod.DeviceSignoutBatchManager()

    async def run():
        batch = manager.start_batch(account_ids=[9], auto_close_browser=True)
        await batch._task
        return batch.to_snapshot()

    snapshot = asyncio.run(run())

    assert snapshot["status"] == "failed"
    assert snapshot["skipped_count"] == 1
    item = snapshot["items"][0]
    assert item["status"] == "skipped"
    assert item["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    assert item["needs_manual"] is False
    assert marked == [9]
    assert saved_cookies == []
    assert fake_bm.stopped == [109]
    automation_job_manager.clear()


def test_change_payments_country_stops_without_manual_resume(monkeypatch):
    config = {
        "cardholder_name": "Owner",
        "address_line1": "1 Main St",
        "city": "New York",
        "state": "NY",
        "postal_code": "10001",
        "card_number": "4242424242424242",
        "card_cvc": "123",
        "expiry_month": "12",
        "expiry_year": "2030",
    }
    monkeypatch.setattr(
        payments_ops,
        "_raise_if_google_account_abandoned",
        lambda _page: (_ for _ in ()).throw(
            payments_ops.PaymentsAccountAbandonedError(current_url=REJECTED_URL)
        ),
    )

    result = payments_ops.change_payments_country_sync(
        object(),
        config,
        "pw",
        target_country="US",
    )

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False
    assert result.extra["current_url"] == REJECTED_URL
    assert "resume_action" not in result.extra


def test_legacy_family_route_skips_group_sync_after_abandoned(monkeypatch):
    from routers import automation

    account = SimpleNamespace(id=11, email="owner@example.com")

    class Query:
        def get(self, account_id):
            return account if account_id == 11 else None

    db = SimpleNamespace(query=lambda _model: Query())
    sync = MagicMock()

    async def fake_run(_profile_id):
        return AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": False},
        )

    monkeypatch.setattr(automation, "_get_profile_id", lambda _account_id, _db: 1)
    monkeypatch.setattr(automation, "run_create_family_group", fake_run)
    monkeypatch.setattr(automation, "sync_group_after_action", sync)

    result = asyncio.run(
        automation.create_family_group(SimpleNamespace(account_id=11), db=db)
    )

    assert result["success"] is False
    assert result["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    sync.assert_not_called()


def test_family_swap_stops_remaining_removals_after_abandoned(monkeypatch):
    from services.automation.orchestrator import swap
    from services.automation.types import CancellationToken

    class WS:
        def __init__(self):
            self.messages = []

        async def send_json(self, payload):
            self.messages.append(payload)

    async def immediate_drain(_ws, _queue, task, _token):
        await task
        return True

    calls = []

    async def fake_remove(profile_id, email, *args, **kwargs):
        calls.append(email)
        return AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": False},
        )

    monkeypatch.setattr(swap, "drain_task_queue", immediate_drain)
    monkeypatch.setattr(swap, "run_remove_family_member", fake_remove)
    ws = WS()

    removed = asyncio.run(
        swap._swap_phase_remove(
            ws,
            __import__("queue").Queue(),
            CancellationToken(),
            1,
            11,
            "pw",
            "",
            ["first@example.com", "second@example.com"],
        )
    )

    assert removed == 0
    assert calls == ["first@example.com"]
    assert any("fail" in str(message) for message in ws.messages)


def test_auto_phone_verify_initial_abandoned_does_not_buy_number(monkeypatch):
    from services import oauth
    from services import sms_api as sms_api_module

    monkeypatch.setattr(oauth, "safe_url", lambda _page: REJECTED_URL)
    monkeypatch.setattr(
        sms_api_module,
        "create_provider",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("must not buy a number for an abandoned account")
        ),
    )

    result = oauth.auto_phone_verify_sync(object(), "https://example.test/verify")

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra["needs_manual"] is False


def test_auto_phone_verify_abandoned_after_purchase_cancels_activation(monkeypatch):
    from models import database
    from models.orm import Config
    from services import oauth
    from services import sms_api as sms_api_module

    config_row = SimpleNamespace(value="1")
    provider_row = SimpleNamespace(
        provider_type="herosms",
        api_key="key",
        name="FakeSms",
        default_service="go",
        default_country=2,
    )

    class Query:
        def __init__(self, row):
            self.row = row

        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return self.row

    class FakeDb:
        def query(self, model):
            return Query(config_row if model is Config else provider_row)

    @contextmanager
    def fake_db_session():
        yield FakeDb()

    class FakeSms:
        def __init__(self):
            self.cancelled = []
            self.finished = []

        def get_number(self, **_kwargs):
            return True, {
                "activation_id": "activation-123",
                "phone_number": "15551234567",
            }

        def cancel(self, activation_id):
            self.cancelled.append(activation_id)
            return "ok"

        def finish(self, activation_id):
            self.finished.append(activation_id)
            return "ok"

    fake_sms = FakeSms()
    normal_url = "https://accounts.google.com/v3/signin/identifier"
    urls = iter([normal_url, normal_url, normal_url, REJECTED_URL])
    next_button = MagicMock()

    monkeypatch.setattr(database, "get_db_session", fake_db_session)
    monkeypatch.setattr(
        sms_api_module,
        "create_provider",
        lambda *_args, **_kwargs: fake_sms,
    )
    monkeypatch.setattr(oauth, "safe_url", lambda _page: next(urls))
    monkeypatch.setattr(oauth, "safe_navigate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(oauth, "_find_phone_input", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(oauth, "safe_input", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        oauth,
        "safe_ele",
        lambda _page, selector, **_kwargs: next_button if selector == "text:Next" else None,
    )
    monkeypatch.setattr(oauth, "safe_click", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(oauth, "wait_page_stable", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(oauth, "sleep_active_cancel", lambda *_args, **_kwargs: None)

    result = oauth.auto_phone_verify_sync(object(), "https://example.test/verify")

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra == {"needs_manual": False}
    assert fake_sms.cancelled == ["activation-123"]
    assert fake_sms.finished == []


def test_auto_phone_verify_stops_polling_when_page_becomes_abandoned(monkeypatch):
    from models import database
    from models.orm import Config
    from services import oauth
    from services import sms_api as sms_api_module

    config_row = SimpleNamespace(value="1")
    provider_row = SimpleNamespace(
        provider_type="herosms",
        api_key="key",
        name="FakeSms",
        default_service="go",
        default_country=2,
    )

    class Query:
        def __init__(self, row):
            self.row = row

        def filter(self, *_args, **_kwargs):
            return self

        def first(self):
            return self.row

    class FakeDb:
        def query(self, model):
            return Query(config_row if model is Config else provider_row)

    @contextmanager
    def fake_db_session():
        yield FakeDb()

    class FakeSms:
        def __init__(self):
            self.status_calls = 0
            self.cancelled = []

        def get_number(self, **_kwargs):
            return True, {
                "activation_id": "activation-456",
                "phone_number": "15557654321",
            }

        def get_status(self, _activation_id):
            self.status_calls += 1
            return "RECEIVED:123456", "Your code is 123456"

        def cancel(self, activation_id):
            self.cancelled.append(activation_id)
            return "ok"

    fake_sms = FakeSms()
    normal_url = "https://accounts.google.com/v3/signin/identifier"
    urls = iter(
        [
            normal_url,  # 初始页面
            normal_url,  # 打开验证链接后
            normal_url,  # 检查是否需要选择验证方式
            normal_url,  # 提交手机号后
            normal_url,  # 开始轮询前
            REJECTED_URL,  # 收到验证码后、输入前
        ]
    )
    next_button = MagicMock()

    monkeypatch.setattr(database, "get_db_session", fake_db_session)
    monkeypatch.setattr(
        sms_api_module,
        "create_provider",
        lambda *_args, **_kwargs: fake_sms,
    )
    monkeypatch.setattr(oauth, "safe_url", lambda _page: next(urls))
    monkeypatch.setattr(oauth, "safe_navigate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(oauth, "_find_phone_input", lambda *_args, **_kwargs: object())
    monkeypatch.setattr(oauth, "safe_input", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        oauth,
        "safe_ele",
        lambda _page, selector, **_kwargs: next_button if selector == "text:Next" else None,
    )
    monkeypatch.setattr(oauth, "safe_click", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(oauth, "wait_page_stable", lambda *_args, **_kwargs: True)
    monkeypatch.setattr(oauth, "sleep_active_cancel", lambda *_args, **_kwargs: None)

    result = oauth.auto_phone_verify_sync(object(), "https://example.test/verify")

    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert fake_sms.status_calls == 1
    assert fake_sms.cancelled == ["activation-456"]


def test_oauth_does_not_return_credential_after_phone_verify_abandoned(monkeypatch):
    from services import oauth, runtime_config

    urls = iter(
        [
            "https://accounts.google.com/v3/signin/identifier",
            "https://oauth2.googleapis.com/token?code=abc",
        ]
    )
    page = MagicMock()

    monkeypatch.setattr(runtime_config, "get_bool", lambda _key: False)
    monkeypatch.setattr(oauth, "safe_url", lambda _page: next(urls))
    monkeypatch.setattr(oauth, "build_auth_url", lambda _state: "https://example.test/auth")
    monkeypatch.setattr(oauth, "safe_navigate", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(oauth, "check_for_code", lambda _url: "abc")
    monkeypatch.setattr(
        oauth,
        "exchange_code_for_tokens",
        lambda _code: {
            "access_token": "access",
            "refresh_token": "refresh",
            "expires_in": 3600,
        },
    )
    monkeypatch.setattr(oauth, "fetch_project_id", lambda _token: "project")
    monkeypatch.setattr(
        oauth,
        "probe_api",
        lambda *_args, **_kwargs: (
            False,
            "needs phone verification",
            "https://example.test/verify",
        ),
    )
    monkeypatch.setattr(
        oauth,
        "auto_phone_verify_sync",
        lambda *_args, **_kwargs: AutomationResult(
            False,
            ABANDONED_STOP_MESSAGE,
            error_code=ErrorCode.ACCOUNT_ABANDONED,
            extra={"needs_manual": False},
        ),
    )

    result = oauth.oauth_sync(page)

    assert result.success is False
    assert result.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert result.extra == {"needs_manual": False}
    page.get_screenshot.assert_not_called()


def test_discover_and_share_google_one_do_not_launch_for_abandoned_account(monkeypatch):
    monkeypatch.setattr(runners, "is_account_abandoned", lambda _account_id: True)

    async def unexpected_launch(*_args, **_kwargs):
        raise AssertionError("abandoned account must not launch a browser")

    monkeypatch.setattr(runners, "_get_or_launch_page", unexpected_launch)

    discover = asyncio.run(runners.run_discover_family(33))
    sharing = asyncio.run(runners.run_enable_google_one_family_sharing(33))

    assert discover.success is False
    assert discover.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert discover.extra == {"needs_manual": False}
    assert sharing.success is False
    assert sharing.error_code == ErrorCode.ACCOUNT_ABANDONED
    assert sharing.extra == {"needs_manual": False}


def test_family_swap_rejects_already_abandoned_account_before_browser(monkeypatch):
    from services.automation.orchestrator import swap
    from services.automation.types import CancellationToken

    class Sink:
        def __init__(self):
            self.messages = []

        async def send_json(self, payload):
            self.messages.append(payload)

    monkeypatch.setattr(swap, "is_account_abandoned", lambda _account_id: True)
    monkeypatch.setattr(
        swap,
        "_swap_resolve_remove_emails",
        lambda _account_id: (_ for _ in ()).throw(
            AssertionError("abandoned account must stop before resolving family members")
        ),
    )
    sink = Sink()

    completed = asyncio.run(
        swap.handle_family_swap(
            sink,
            __import__("queue").Queue(),
            CancellationToken(),
            None,
            33,
            "pw",
            "",
            [],
        )
    )

    assert completed is True
    assert sink.messages[-1]["success"] is False
    assert sink.messages[-1]["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    assert sink.messages[-1]["extra"] == {"needs_manual": False}


def test_abandoned_error_is_not_masked_by_earlier_failure(monkeypatch):
    from routers import automation_ws as automation_ws_mod
    from services.automation.types import CancellationToken

    class Sink:
        def __init__(self):
            self.messages = []

        async def send_json(self, payload):
            self.messages.append(payload)

    async def immediate_drain(sink, queue, task, _token):
        await task
        return True

    async def task_factory(item, _on_step):
        if item == "failed@example.com":
            return AutomationResult(False, "临时失败", error_code=ErrorCode.NETWORK_ERROR)
        if item == "abandoned@example.com":
            return AutomationResult(
                False,
                ABANDONED_STOP_MESSAGE,
                error_code=ErrorCode.ACCOUNT_ABANDONED,
            )
        raise AssertionError("abandoned account must stop the remaining same-account items")

    monkeypatch.setattr(automation_ws_mod, "drain_task_queue", immediate_drain)
    sink = Sink()

    completed = asyncio.run(
        automation_ws_mod._run_batch_operation(
            sink,
            __import__("queue").Queue(),
            ["failed@example.com", "abandoned@example.com", "must-not-run@example.com"],
            "测试操作",
            "批量测试",
            task_factory,
            CancellationToken(),
            on_success=lambda _item, _result: None,
            on_failure=lambda _item, _result: None,
        )
    )

    assert completed is True
    assert sink.messages[-1]["error_code"] == ErrorCode.ACCOUNT_ABANDONED.value
    assert sink.messages[-1]["extra"] == {"needs_manual": False}
    assert "剩余 1 项" in sink.messages[-1]["message"]
