"""noVNC 静态服务、受限 VNC Token 鉴权与 WS-to-TCP 代理测试。"""
from __future__ import annotations

import asyncio
import socket
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

import config
from deps import (
    create_access_token,
    create_browser_cdp_token,
    create_vnc_token,
    decode_browser_cdp_token,
    decode_vnc_token,
    verify_vnc_token,
    verify_ws_token,
)
from models.database import get_db
from routers import vnc


@pytest.fixture
def fake_vnc_server():
    """启动仅监听 127.0.0.1 的极简回环 TCP 回显服务，模拟 x11vnc。"""
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(("127.0.0.1", 0))
    srv.listen(5)
    port = srv.getsockname()[1]
    stop_event = threading.Event()

    def _serve():
        srv.settimeout(0.2)
        while not stop_event.is_set():
            try:
                conn, _ = srv.accept()
            except TimeoutError:
                continue
            except OSError:
                break
            with conn:
                conn.sendall(b"RFB 003.008\n")
                data = conn.recv(1024)
                if data:
                    conn.sendall(b"ECHO:" + data)

    thread = threading.Thread(target=_serve, daemon=True)
    thread.start()
    try:
        yield port
    finally:
        stop_event.set()
        srv.close()
        thread.join(timeout=2)


@pytest.fixture
def vnc_app(tmp_path, monkeypatch, fake_vnc_server):
    novnc_dir = tmp_path / "novnc"
    (novnc_dir / "app").mkdir(parents=True)
    (novnc_dir / "vnc.html").write_text("<html><body>noVNC</body></html>", encoding="utf-8")
    (novnc_dir / "app" / "ui.js").write_text("export default {};", encoding="utf-8")
    (tmp_path / "secret.txt").write_text("DO_NOT_LEAK", encoding="utf-8")

    monkeypatch.setenv("ACCOPS_NOVNC_DIR", str(novnc_dir))
    monkeypatch.setenv("ACCOPS_VNC_PORT", str(fake_vnc_server))

    app = FastAPI()
    app.include_router(vnc.router, prefix="/api/v1")
    app.include_router(vnc.assets_router, prefix="/api/v1")
    app.include_router(vnc.ws_router, prefix="/api/v1")

    def _fake_db():
        yield None

    app.dependency_overrides[get_db] = _fake_db
    return app


def test_vnc_token_scope_is_isolated():
    access = create_access_token({"sub": "admin"})
    vnc_tok = create_vnc_token(10)

    assert verify_ws_token(access) is True
    assert verify_vnc_token(access) is False

    assert verify_vnc_token(vnc_tok) is True
    assert verify_ws_token(vnc_tok) is False


def test_browser_cdp_token_scope_is_isolated():
    access = create_access_token({"sub": "admin"})
    cdp_tok = create_browser_cdp_token(2, profile_id=9, viewer_id="viewer-1")

    payload = decode_browser_cdp_token(cdp_tok)
    assert payload is not None
    assert payload["sub"] == "browser_cdp"
    assert payload["scope"] == "browser_cdp"
    assert payload["profile_id"] == 9
    assert payload["viewer_id"] == "viewer-1"
    assert "exp" in payload
    assert decode_browser_cdp_token(access) is None
    assert decode_vnc_token(cdp_tok) is None
    assert verify_vnc_token(cdp_tok) is False
    assert verify_ws_token(cdp_tok) is False


def test_vnc_token_carries_target_focus_lease():
    token = create_vnc_token(10, profile_id=23, focus_lease_id="lease-abc")

    payload = decode_vnc_token(token)
    assert payload is not None
    assert payload["profile_id"] == 23
    assert payload["focus_lease_id"] == "lease-abc"
    assert verify_vnc_token(token) is True


def test_vnc_status_and_session_require_normal_jwt(vnc_app):
    access = create_access_token({"sub": "admin"})
    vnc_tok = create_vnc_token(10)

    with TestClient(vnc_app) as client:
        assert client.get("/api/v1/vnc/status").status_code in (401, 403)
        # VNC 受限 token 不得访问普通 HTTP 管理接口
        assert client.get(
            "/api/v1/vnc/status",
            headers={"Authorization": f"Bearer {vnc_tok}"},
        ).status_code == 401

        res = client.get(
            "/api/v1/vnc/status",
            headers={"Authorization": f"Bearer {access}"},
        )
        assert res.status_code == 200
        assert res.json()["available"] is True

        sess = client.post(
            "/api/v1/vnc/session",
            headers={"Authorization": f"Bearer {access}"},
            json={},
        )
        assert sess.status_code == 200
        body = sess.json()
        assert body["available"] is True
        assert body["mode"] == "docker"
        assert body["viewer_url"].startswith("/api/v1/novnc/vnc.html#autoconnect=1")
        assert "api%2Fv1%2Fws%2Fvnc%3Ftoken%3D" in body["viewer_url"]


def test_vnc_session_binds_focus_lease_to_running_target(vnc_app, monkeypatch):
    calls: list[tuple[int, bool]] = []

    async def _available():
        return True, ""

    def _focus(profile_id: int, **kwargs):
        calls.append((profile_id, kwargs.get("only_if_needed", False)))
        return True

    monkeypatch.setattr(vnc, "check_vnc_available", _available)
    monkeypatch.setattr(vnc.browser_manager, "focus_window", _focus)

    access = create_access_token({"sub": "admin"})
    with TestClient(vnc_app) as client:
        res = client.post(
            "/api/v1/vnc/session",
            headers={"Authorization": f"Bearer {access}"},
            json={"profile_id": 7},
        )

    assert res.status_code == 200
    assert res.json()["focused"] is True
    assert res.json()["profile_id"] == 7
    assert calls == [(7, False)]

    encoded_path = res.json()["viewer_url"].split("path=", 1)[1]
    from urllib.parse import unquote

    token = unquote(encoded_path).split("token=", 1)[1]
    payload = decode_vnc_token(token)
    assert payload is not None
    assert payload["profile_id"] == 7
    assert payload["focus_lease_id"]


def test_desktop_vnc_session_uses_cdp_stream_without_focusing_window(vnc_app, monkeypatch):
    calls: list[int] = []

    def _focus(profile_id: int, **kwargs):
        calls.append(profile_id)
        return True

    monkeypatch.setattr(config, "DESKTOP", True)
    monkeypatch.setenv("ACCOPS_NOVNC_DIR", "/path/that/does/not/exist")
    monkeypatch.setattr(vnc.browser_manager, "focus_window", _focus)
    monkeypatch.setattr(vnc, "_active_focus_lease", None)
    monkeypatch.setattr(vnc, "_resolve_desktop_profile_id", lambda payload: 7)
    grants: list[tuple[str, int, float]] = []

    def _create_grant(*, session_id: str, profile_id: int, expires_at: float):
        grants.append((session_id, profile_id, expires_at))
        return True

    monkeypatch.setattr(vnc.viewer_hub, "create_grant", _create_grant)

    access = create_access_token({"sub": "admin"})
    headers = {"Authorization": f"Bearer {access}"}
    with TestClient(vnc_app) as client:
        status_response = client.get("/api/v1/vnc/status", headers=headers)
        session_response = client.post(
            "/api/v1/vnc/session",
            headers=headers,
            json={"profile_id": 7},
        )

    assert status_response.json() == {"available": True, "mode": "cdp", "reason": ""}
    assert session_response.status_code == 200
    body = session_response.json()
    assert body["available"] is True
    assert body["mode"] == "cdp"
    assert body["viewer_url"] == ""
    assert body["stream_url"] == "/api/v1/ws/browser-cdp"
    assert body["expires_in"] == vnc.BROWSER_CDP_TOKEN_TTL_MINUTES * 60
    assert body["focused"] is False
    assert body["profile_id"] == 7
    assert body["protocol_version"] == 1
    assert grants == [(body["session_id"], 7, grants[0][2])]

    payload = decode_browser_cdp_token(body["stream_token"])
    assert payload is not None
    assert payload["profile_id"] == 7
    assert payload["viewer_id"] == body["session_id"]
    assert calls == []


def test_desktop_browser_cdp_websocket_claims_token_once(vnc_app, monkeypatch):
    served: list[tuple[str, int, str]] = []
    manual_views: list[tuple[str, int, str]] = []

    async def _serve(ws, *, session_id: str, profile_id: int, viewer_id: str):
        served.append((session_id, profile_id, viewer_id))

    monkeypatch.setattr(config, "DESKTOP", True)
    monkeypatch.setattr(vnc, "serve_browser_view", _serve)
    monkeypatch.setattr(vnc.browser_manager, "is_running", lambda profile_id: profile_id == 7)
    monkeypatch.setattr(
        vnc.browser_manager,
        "open_manual_view",
        lambda profile_id: manual_views.append(("open", profile_id, "")),
    )
    monkeypatch.setattr(
        vnc.browser_manager,
        "close_manual_view",
        lambda profile_id: manual_views.append(("close", profile_id, "")),
    )
    token = create_browser_cdp_token(2, profile_id=7, viewer_id="viewer-ws")
    vnc.viewer_hub.create_grant(
        session_id="viewer-ws",
        profile_id=7,
        expires_at=time.time() + 30,
    )

    with TestClient(vnc_app) as client:
        with client.websocket_connect(
            "/api/v1/ws/browser-cdp",
            subprotocols=["accops.cdp.v1", f"accops.auth.{token}"],
        ) as ws:
            assert ws.accepted_subprotocol == "accops.cdp.v1"

        with pytest.raises(WebSocketDisconnect) as replay, client.websocket_connect(
            "/api/v1/ws/browser-cdp",
            subprotocols=["accops.cdp.v1", f"accops.auth.{token}"],
        ):
            pass
        assert replay.value.code == 4001

    assert served == [("viewer-ws", 7, "viewer-ws")]
    assert manual_views == [("open", 7, ""), ("close", 7, "")]


def test_desktop_browser_cdp_websocket_rejects_docker_and_bad_subprotocol(vnc_app, monkeypatch):
    token = create_browser_cdp_token(2, profile_id=7, viewer_id="viewer-ws")

    with TestClient(vnc_app) as client:
        monkeypatch.setattr(config, "DESKTOP", False)
        with (
            pytest.raises(WebSocketDisconnect) as docker,
            client.websocket_connect(
                "/api/v1/ws/browser-cdp",
                subprotocols=["accops.cdp.v1", f"accops.auth.{token}"],
            ),
        ):
            pass
        assert docker.value.code == 4003

        monkeypatch.setattr(config, "DESKTOP", True)
        with (
            pytest.raises(WebSocketDisconnect) as missing_protocol,
            client.websocket_connect("/api/v1/ws/browser-cdp"),
        ):
            pass
        assert missing_protocol.value.code == 4001


def test_focus_keeper_keeps_refocusing_until_lease_lost(monkeypatch):
    current = iter([True, True, False])
    calls: list[tuple[int, bool]] = []

    monkeypatch.setattr(vnc, "_focus_lease_is_current", lambda *_: next(current))
    monkeypatch.setattr(vnc, "VNC_FOCUS_REFRESH_SECONDS", 0)

    def _focus(profile_id: int, **kwargs):
        calls.append((profile_id, kwargs.get("only_if_needed", False)))
        return True

    monkeypatch.setattr(vnc.browser_manager, "focus_window", _focus)
    asyncio.run(vnc._keep_target_window_focused(11, "lease-current"))

    assert calls == [(11, True), (11, True)]


def test_novnc_static_assets_mime_and_traversal_blocked(vnc_app):
    with TestClient(vnc_app) as client:
        html = client.get("/api/v1/novnc/vnc.html")
        assert html.status_code == 200
        assert "noVNC" in html.text

        js = client.get("/api/v1/novnc/app/ui.js")
        assert js.status_code == 200
        assert "javascript" in js.headers["content-type"]

        # 路径穿越必须被拦截
        traversal = client.get("/api/v1/novnc/%2e%2e/secret.txt")
        assert traversal.status_code == 404


def test_vnc_websocket_proxy_auth_and_bidirectional_stream(vnc_app):
    access = create_access_token({"sub": "admin"})
    vnc_tok = create_vnc_token(10)

    with TestClient(vnc_app) as client:
        # 无 token 或普通 access token 均被拒绝
        with pytest.raises(WebSocketDisconnect) as exc_no_tok, client.websocket_connect(
            "/api/v1/ws/vnc"
        ):
            pass
        assert exc_no_tok.value.code == 4001

        with pytest.raises(WebSocketDisconnect) as exc_access, client.websocket_connect(
            f"/api/v1/ws/vnc?token={access}"
        ):
            pass
        assert exc_access.value.code == 4001

        # 合法 VNC token 可建立双向二进制流代理
        with client.websocket_connect(
            f"/api/v1/ws/vnc?token={vnc_tok}",
            subprotocols=["binary"],
        ) as ws:
            greeting = ws.receive_bytes()
            assert greeting == b"RFB 003.008\n"
            ws.send_bytes(b"RFB 003.008\n")
            echoed = ws.receive_bytes()
            assert echoed == b"ECHO:RFB 003.008\n"
