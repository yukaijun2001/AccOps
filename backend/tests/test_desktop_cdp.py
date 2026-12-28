"""桌面端 CDP 人工画面：令牌租约、帧编码、输入转发与断线重连测试。"""
from __future__ import annotations

import asyncio
import json
import time

from services import desktop_cdp
from services.desktop_cdp import (
    DesktopCdpViewerSession,
    ViewerHub,
    ViewerTarget,
    encode_frame,
)


class _FakeConnection:
    def __init__(self, *, closed: bool = False) -> None:
        self.closed = closed
        self.commands: list[tuple[str, dict]] = []

    async def command(self, method: str, params: dict | None = None, **kwargs):
        self.commands.append((method, params or {}))
        return {}

    async def close(self) -> None:
        self.closed = True


class _FakeWebSocket:
    def __init__(self, messages: list[dict] | None = None) -> None:
        self.messages = list(messages or [])
        self.sent: list[dict] = []
        self.closed: list[tuple[int, str]] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def send_bytes(self, payload: bytes) -> None:
        raise AssertionError("此用例不发送画面")

    async def receive(self) -> dict:
        if self.messages:
            return self.messages.pop(0)
        return {"type": "websocket.disconnect"}

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))


def test_viewer_hub_grant_is_one_time_and_new_session_takes_over():
    hub = ViewerHub()
    expires = time.time() + 30
    assert hub.create_grant(session_id="first", profile_id=7, expires_at=expires)
    assert hub.create_grant(session_id="second", profile_id=7, expires_at=expires)

    assert hub.claim("first", 7) is False
    assert hub.claim("second", 7) is True
    assert hub.claim("second", 7) is False
    assert hub.is_current(7, "second") is True

    hub.release("second")
    assert hub.is_current(7, "second") is False


def test_viewer_hub_rejects_expired_and_wrong_profile_grants():
    hub = ViewerHub()
    assert hub.create_grant(session_id="expired", profile_id=7, expires_at=time.time() - 1)
    assert hub.claim("expired", 7) is False

    assert hub.create_grant(session_id="valid", profile_id=7, expires_at=time.time() + 30)
    assert hub.claim("valid", 8) is False
    assert hub.claim("valid", 7) is True


def test_encode_frame_uses_big_endian_length_prefixed_header():
    packet = encode_frame(
        seq=12,
        target_id="tab-1",
        input_width=1440,
        input_height=900,
        metadata={"deviceWidth": 1440},
        jpeg=b"\xff\xd8\xff\xd9",
    )
    header_length = int.from_bytes(packet[:4], "big")
    header = json.loads(packet[4 : 4 + header_length].decode("utf-8"))

    assert header == {
        "v": 1,
        "type": "frame",
        "seq": 12,
        "target_id": "tab-1",
        "input_width": 1440,
        "input_height": 900,
        "metadata": {"deviceWidth": 1440},
    }
    assert packet[4 + header_length :] == b"\xff\xd8\xff\xd9"


def test_input_dispatch_maps_pointer_wheel_keyboard_and_ime(monkeypatch):
    monkeypatch.setattr(desktop_cdp.viewer_hub, "is_current", lambda *_: True)
    session = DesktopCdpViewerSession(
        _FakeWebSocket(),
        session_id="viewer",
        profile_id=7,
        viewer_id="viewer",
    )
    connection = _FakeConnection()
    session._connection = connection
    session._input_width = 1000
    session._input_height = 500

    async def run():
        await session._dispatch_input(
            {
                "type": "pointer",
                "action": "down",
                "x": 0.25,
                "y": 0.5,
                "button": "right",
                "buttons": 2,
                "click_count": 2,
                "modifiers": 8,
            }
        )
        await session._dispatch_input(
            {
                "type": "wheel",
                "x": 0.5,
                "y": 0.5,
                "delta_x": 1,
                "delta_y": -120,
                "modifiers": 0,
            }
        )
        await session._dispatch_input(
            {
                "type": "key",
                "action": "down",
                "key": "Enter",
                "code": "Enter",
                "text": "\r",
                "virtual_key": 13,
                "modifiers": 0,
            }
        )
        await session._dispatch_input(
            {
                "type": "ime",
                "action": "set",
                "text": "拼音",
                "selection_start": 2,
                "selection_end": 2,
            }
        )

    asyncio.run(run())

    assert connection.commands[0] == (
        "Input.dispatchMouseEvent",
        {
            "type": "mousePressed",
            "x": 249.75,
            "y": 249.5,
            "button": "right",
            "buttons": 2,
            "clickCount": 2,
            "modifiers": 8,
        },
    )
    assert connection.commands[1][0] == "Input.dispatchMouseEvent"
    assert connection.commands[1][1]["type"] == "mouseWheel"
    assert connection.commands[1][1]["deltaY"] == -120
    assert connection.commands[2] == (
        "Input.dispatchKeyEvent",
        {
            "type": "keyDown",
            "key": "Enter",
            "code": "Enter",
            "windowsVirtualKeyCode": 13,
            "modifiers": 0,
            "autoRepeat": False,
            "text": "\r",
            "unmodifiedText": "\r",
        },
    )
    assert connection.commands[3] == (
        "Input.imeSetComposition",
        {"text": "拼音", "selectionStart": 2, "selectionEnd": 2},
    )


def test_release_all_does_not_deadlock_and_sends_ack(monkeypatch):
    monkeypatch.setattr(desktop_cdp.viewer_hub, "is_current", lambda *_: True)
    websocket = _FakeWebSocket()
    session = DesktopCdpViewerSession(
        websocket,
        session_id="viewer",
        profile_id=7,
        viewer_id="viewer",
    )
    connection = _FakeConnection()
    session._connection = connection
    session._tracker.mouse_buttons.add("left")
    session._tracker.keys["KeyA"] = ("KeyA", 65, 0, "a")

    asyncio.run(session._dispatch_input({"type": "release_all"}))

    assert [method for method, _ in connection.commands] == [
        "Input.dispatchKeyEvent",
        "Input.dispatchMouseEvent",
    ]
    assert websocket.sent == [{"type": "released"}]
    assert session._tracker.mouse_buttons == set()
    assert session._tracker.keys == {}


def test_superseded_viewer_cannot_forward_input(monkeypatch):
    websocket = _FakeWebSocket()
    session = DesktopCdpViewerSession(
        websocket,
        session_id="viewer-old",
        profile_id=7,
        viewer_id="viewer-old",
    )
    connection = _FakeConnection()
    session._connection = connection
    monkeypatch.setattr(desktop_cdp.viewer_hub, "is_current", lambda *_: False)

    asyncio.run(
        session._dispatch_input(
            {
                "type": "text",
                "text": "must not reach the browser",
            }
        )
    )

    assert connection.commands == []
    assert websocket.sent == []


def test_input_loop_reports_bad_messages_and_stays_alive(monkeypatch):
    websocket = _FakeWebSocket(
        [
            {"type": "websocket.receive", "text": "not json"},
            {"type": "websocket.receive", "text": "[]"},
            {"type": "websocket.disconnect"},
        ]
    )
    session = DesktopCdpViewerSession(
        websocket,
        session_id="viewer",
        profile_id=7,
        viewer_id="viewer",
    )
    monkeypatch.setattr(desktop_cdp, "MAX_CLIENT_MESSAGE_BYTES", 16)
    monkeypatch.setattr(desktop_cdp.viewer_hub, "is_current", lambda *_: True)

    asyncio.run(session._input_loop())

    # 超过大小限制的消息也只返回控制错误，后续消息仍能继续消费直到 disconnect。
    assert websocket.sent[0]["type"] == "error"
    assert "JSON" in websocket.sent[0]["message"]
    assert websocket.sent[1]["type"] == "error"


def test_retarget_loop_reconnects_closed_same_target(monkeypatch):
    target = ViewerTarget("tab-1", "https://example.test", "Verify", "ws://127.0.0.1/devtools/page/1")
    websocket = _FakeWebSocket()
    session = DesktopCdpViewerSession(
        websocket,
        session_id="viewer",
        profile_id=7,
        viewer_id="viewer",
    )
    first_connection = _FakeConnection(closed=True)
    attempts = 0

    async def fake_connect(selected, *, initial):
        nonlocal attempts
        attempts += 1
        session._target = selected
        session._connection = first_connection if attempts == 1 else _FakeConnection()
        if attempts == 2:
            session._stop.set()

    class _Manager:
        @staticmethod
        def is_running(profile_id: int) -> bool:
            return profile_id == 7

        @staticmethod
        def touch_activity(profile_id: int) -> None:
            return None

        @staticmethod
        def get_instance(profile_id: int):
            return type("Instance", (), {"port": 9222, "data_dir": "", "last_action": "login"})()

    monkeypatch.setattr(desktop_cdp, "TARGET_REFRESH_SECONDS", 0)
    monkeypatch.setattr(desktop_cdp, "browser_manager", _Manager)
    monkeypatch.setattr(desktop_cdp.viewer_hub, "is_current", lambda *_: True)
    monkeypatch.setattr(desktop_cdp, "fetch_viewer_target", lambda *args, **kwargs: target)
    monkeypatch.setattr(session, "_connect_target", fake_connect)

    asyncio.run(session._retarget_loop())

    assert attempts == 2
