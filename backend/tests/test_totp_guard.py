"""TOTP 验证码去重与新鲜度保护单测。"""

import pyotp

from services import auth_steps, totp_guard

TOTP_PERIOD = totp_guard.TOTP_PERIOD
SECRET = pyotp.random_base32(length=32)


class _FakeClock:
    def __init__(self, now: float):
        self.now = float(now)
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _step_start(now: float) -> float:
    return now - (now % TOTP_PERIOD)


def _code_at(secret: str, at: float) -> str:
    return pyotp.TOTP(secret).at(int(at) - int(at) % TOTP_PERIOD)


def test_claim_returns_current_code_when_unused_and_fresh():
    clock = _FakeClock(_step_start(1_000_000.0) + 5.0)  # 25 秒有效期
    code = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    assert code == _code_at(SECRET, clock.now)
    assert clock.sleeps == []


def test_claim_waits_for_next_window_when_current_code_was_already_used():
    start = _step_start(1_000_000.0) + 5.0  # 当前窗口还剩 25 秒
    clock = _FakeClock(start)
    first = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    assert first == _code_at(SECRET, start)

    second = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    assert second != first
    assert clock.sleeps == [25.5]
    assert int(clock.now // TOTP_PERIOD) == int(start // TOTP_PERIOD) + 1
    assert second == _code_at(SECRET, clock.now)


def test_claim_avoids_code_left_in_page_input_and_recomputes():
    """页面输入框里残留的旧验证码必须被避开（对应 "Wrong code" 页面重新提交）。"""
    clock = _FakeClock(_step_start(1_000_000.0) + 3.0)  # 当前窗口还剩 27 秒
    old_code = _code_at(SECRET, clock.now)
    code = totp_guard.claim_totp_code(
        SECRET,
        avoid_codes={old_code},
        now_fn=clock.time,
        sleep_fn=clock.sleep,
    )
    assert code != old_code
    assert code == _code_at(SECRET, clock.now)
    assert clock.sleeps == [27.5]


def test_claim_waits_when_remaining_validity_is_too_short():
    clock = _FakeClock(_step_start(1_000_000.0) + 28.0)  # 只剩 2 秒
    code = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    assert clock.sleeps == [2.5]
    assert code == _code_at(SECRET, clock.now)


def test_release_allows_immediate_retry_after_fill_or_click_failure():
    clock = _FakeClock(_step_start(1_000_000.0) + 5.0)
    first = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    totp_guard.release_totp_code(SECRET, first)
    second = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    assert second == first
    assert clock.sleeps == []


def test_same_secret_with_spaces_shares_the_same_reservation():
    clock = _FakeClock(_step_start(1_000_000.0) + 5.0)
    spaced = " ".join(SECRET[i : i + 4] for i in range(0, len(SECRET), 4))
    first = totp_guard.claim_totp_code(SECRET, now_fn=clock.time, sleep_fn=clock.sleep)
    second = totp_guard.claim_totp_code(spaced, now_fn=clock.time, sleep_fn=clock.sleep)
    assert second != first


def test_enter_totp_recomputes_new_code_instead_of_resubmitting_old_input_code(monkeypatch):
    """输入框已有旧验证码时，enter_totp 必须填写与旧码不同的新验证码。"""
    start = _step_start(1_000_000.0) + 5.0
    clock = _FakeClock(start)
    old_code = _code_at(SECRET, start)
    submitted: list[str] = []

    monkeypatch.setattr(auth_steps, "safe_url", lambda page: "https://accounts.google.com/v3/signin/challenge/totp")
    monkeypatch.setattr(auth_steps, "safe_ele", lambda *a, **kw: object())
    monkeypatch.setattr(auth_steps, "safe_input", lambda el, val, **kw: submitted.append(val) or True)
    monkeypatch.setattr(auth_steps, "safe_click", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps, "wait_page_stable", lambda *a, **kw: True)
    monkeypatch.setattr(auth_steps.time, "time", clock.time)
    monkeypatch.setattr(auth_steps.time, "sleep", clock.sleep)
    monkeypatch.setattr(
        auth_steps,
        "_probe_visible_input_js",
        lambda page, css: {
            "ready": True,
            "has_visible": True,
            "value_len": 6,
            "value": submitted[-1] if submitted else old_code,
        },
    )

    assert auth_steps.enter_totp(object(), SECRET, timeout=1) is True

    assert len(submitted) == 1
    assert submitted[0] != old_code
    assert submitted[0] == _code_at(SECRET, clock.now)
