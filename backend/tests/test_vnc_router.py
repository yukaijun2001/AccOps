"""noVNC 静态服务、受限 VNC Token 鉴权与 WS-to-TCP 代理测试。"""
from __future__ import annotations

import socket
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from deps import create_access_token, create_vnc_token, verify_vnc_token, verify_ws_token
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
        assert body["viewer_url"].startswith("/api/v1/novnc/vnc.html#autoconnect=1")
        assert "api%2Fv1%2Fws%2Fvnc%3Ftoken%3D" in body["viewer_url"]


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
