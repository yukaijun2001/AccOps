"""随桌面安装包分发的 fingerprint-chromium 内核启动参数测试。"""
from __future__ import annotations

import zlib
from types import SimpleNamespace

from services import browser


def _profile(**overrides):
    values = {
        "id": 42,
        "language": "en-US",
        "user_agent": "",
        "webrtc_disabled": True,
        "screen_width": 1440,
        "screen_height": 900,
        "os_type": "macos",
        "timezone": "",
        "proxy_type": "",
        "proxy_host": "",
        "proxy_port": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def test_fingerprint_args_enabled_for_bundled_kernel(monkeypatch):
    monkeypatch.setenv("ACCOPS_CHROMIUM_FINGERPRINT", "1")
    profile = _profile(os_type="windows", timezone="America/New_York", language="ja-JP")

    co = browser.build_chromium_options(46001, "/tmp/profile-fp", profile, in_docker=False)
    args = set(co.arguments)

    expected_seed = (zlib.crc32(b"accops-browser-profile:42") % 2_000_000_000) + 1
    assert f"--fingerprint={expected_seed}" in args
    assert "--fingerprint-brand=Chrome" in args
    assert "--fingerprint-platform=windows" in args
    assert "--timezone=America/New_York" in args
    assert "--disable-non-proxied-udp" in args
    # 原有参数保持不变
    assert "--lang=ja-JP" in args
    assert "--accept-lang=ja-JP" in args
    assert "--disable-blink-features=AutomationControlled" in args
    assert "--no-sandbox" not in args


def test_fingerprint_args_absent_for_stock_chromium(monkeypatch):
    monkeypatch.delenv("ACCOPS_CHROMIUM_FINGERPRINT", raising=False)
    profile = _profile(timezone="America/New_York")

    co = browser.build_chromium_options(46002, "/tmp/profile-stock", profile, in_docker=False)
    args = set(co.arguments)

    assert not any(arg.startswith("--fingerprint") for arg in args)
    assert not any(arg.startswith("--timezone") for arg in args)
    assert "--disable-non-proxied-udp" not in args


def test_fingerprint_seed_is_stable_and_unique_per_profile():
    first = browser.fingerprint_seed_for_profile(_profile(id=7))
    again = browser.fingerprint_seed_for_profile(_profile(id=7))
    other = browser.fingerprint_seed_for_profile(_profile(id=8))

    assert first == again
    assert first != other
    assert 1 <= first <= 2_000_000_000
    assert browser.fingerprint_seed_for_profile(_profile(id=None)) is None


def test_fingerprint_platform_mapping():
    assert browser._fingerprint_platform_for_profile(_profile(os_type="macos"), None) == "macos"
    assert browser._fingerprint_platform_for_profile(_profile(os_type="windows"), None) == "windows"
    assert browser._fingerprint_platform_for_profile(_profile(os_type="linux"), None) == "linux"
    # 配置缺失或无法识别时回落到宿主机平台
    assert browser._fingerprint_platform_for_profile(_profile(os_type=""), "darwin") == "macos"
    assert browser._fingerprint_platform_for_profile(_profile(os_type="plan9"), "win32") == "windows"


def test_fingerprint_optional_args_follow_profile(monkeypatch):
    monkeypatch.setenv("ACCOPS_CHROMIUM_FINGERPRINT", "true")
    profile = _profile(webrtc_disabled=False, timezone="")

    args = set(
        browser.build_chromium_options(46003, "/tmp/profile-opt", profile, in_docker=False).arguments
    )
    assert "--disable-non-proxied-udp" not in args
    assert not any(arg.startswith("--timezone") for arg in args)
    assert "--fingerprint-brand=Chrome" in args


def test_fingerprint_args_without_profile_id_skip_seed_but_keep_brand(monkeypatch):
    monkeypatch.setenv("ACCOPS_CHROMIUM_FINGERPRINT", "on")
    co = browser.build_chromium_options(46004, "/tmp/profile-none", None, in_docker=False)
    args = set(co.arguments)

    assert not any(arg.startswith("--fingerprint=") for arg in args)
    assert "--fingerprint-brand=Chrome" in args
