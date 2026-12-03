"""聊天室客户端的协议解析与失败路径测试。"""
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from camrelay.room_client import RoomAPIError, RoomClient


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _reply(self, status, data):
        raw = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0"))
        if length:
            self.rfile.read(length)

    def do_POST(self):
        self._read_body()
        if self.path == "/api/rooms/create":
            self._reply(200, {"ok": True, "room_id": "r_1", "room_code": "ABC123",
                              "member_id": "m_1", "member_token": "token-1",
                              "room": {"name": "测试", "max_members": 4},
                              "expires_at": 1730000000})
            return
        if self.path == "/api/rooms/join":
            self._reply(409, {"ok": False, "error": "room_full", "message": "房间人数已满"})
            return
        self._reply(200, {"ok": True})

    def do_GET(self):
        if self.path == "/api/rooms/by-code/ABC123":
            self._reply(200, {"ok": True, "exists": True, "name": "测试",
                              "member_count": 1, "max_members": 4})
            return
        self._reply(404, {"ok": False, "error": "room_not_found", "message": "房间不存在"})

    def log_message(self, *_args):
        pass


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{srv.server_port}"
    finally:
        srv.shutdown()
        thread.join(timeout=2)


def test_create_and_join_response_parse(server):
    client = RoomClient(server, retries=0)
    created = client.create("测试", "电脑", "cam-a1")
    assert created["room_code"] == "ABC123"
    assert client.member_token == "token-1"
    checked = client.by_code("abc123")
    assert checked["exists"] is True
    assert checked["member_count"] == 1


def test_error_code_maps_to_exception(server):
    with pytest.raises(RoomAPIError) as caught:
        RoomClient(server, retries=0).join("ABC123", "手机")
    assert caught.value.code == "room_full"
    assert caught.value.status == 409
    assert "人数已满" in str(caught.value)


def test_timeout_maps_to_network_error(monkeypatch):
    def timeout(*_args, **_kwargs):
        raise TimeoutError("测试超时")

    monkeypatch.setattr("urllib.request.urlopen", timeout)
    with pytest.raises(RoomAPIError) as caught:
        RoomClient("http://unused", timeout=0.01, retries=0).by_code("ABC123")
    assert caught.value.code == "network_error"
    assert "超时" in str(caught.value)


def test_missing_token_is_rejected_before_network():
    with pytest.raises(RoomAPIError) as caught:
        RoomClient("http://unused", retries=0).state()
    assert caught.value.code == "invalid_token"
