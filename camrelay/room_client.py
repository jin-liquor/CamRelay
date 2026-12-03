"""纯 Python 客户端：调用 CamRelay 聊天室控制 API。"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request


ERROR_MESSAGES = {
    "invalid_request": "房间信息不完整或格式不正确",
    "room_not_found": "房间码不存在或房间已过期",
    "room_full": "房间人数已满",
    "invalid_token": "房间身份已失效，请重新加入",
    "persist_failed": "服务器保存房间状态失败，请稍后重试",
}


class RoomAPIError(Exception):
    def __init__(self, code: str, message: str, status: int = 0):
        self.code = code
        self.status = status
        super().__init__(message or ERROR_MESSAGES.get(code, "聊天室请求失败"))


class RoomClient:
    """小型同步 HTTP 客户端；调用方负责在线程中执行网络方法。"""

    def __init__(self, base_url: str, timeout: float = 8.0, retries: int = 1):
        self.base_url = base_url.rstrip("/")
        self.timeout = max(0.1, float(timeout))
        self.retries = max(0, int(retries))
        self.member_token = ""

    def _request(self, method: str, path: str, payload=None, authenticated=False):
        headers = {"Accept": "application/json"}
        body = None
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if authenticated:
            if not self.member_token:
                raise RoomAPIError("invalid_token", "房间身份凭据缺失")
            headers["X-Member-Token"] = self.member_token
        req = urllib.request.Request(self.base_url + path, data=body,
                                     headers=headers, method=method)
        last_error = None
        for attempt in range(self.retries + 1):
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as response:
                    data = json.loads(response.read().decode("utf-8"))
                if not data.get("ok", False):
                    code = str(data.get("error", "request_failed"))
                    raise RoomAPIError(code, data.get("message") or
                                       ERROR_MESSAGES.get(code, "聊天室请求失败"))
                return data
            except urllib.error.HTTPError as exc:
                try:
                    data = json.loads(exc.read().decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    data = {}
                code = str(data.get("error", "request_failed"))
                raise RoomAPIError(code, data.get("message") or
                                   ERROR_MESSAGES.get(code, "聊天室请求失败"),
                                   exc.code) from exc
            except (TimeoutError, urllib.error.URLError, OSError) as exc:
                last_error = exc
                if attempt < self.retries:
                    continue
                raise RoomAPIError("network_error", f"连接聊天室服务失败：{exc}") from exc
        raise RoomAPIError("network_error", f"连接聊天室服务失败：{last_error}")

    def create(self, name: str, member_name: str = "我的设备",
               stream_path: str = "", max_members: int = 4):
        data = self._request("POST", "/api/rooms/create", {
            "name": name, "member_name": member_name,
            "stream_path": stream_path, "max_members": int(max_members),
        })
        self.member_token = data.get("member_token", "")
        return data

    def join(self, room_code: str, member_name: str, stream_path: str = "",
             device_id: str = "", member_token: str | None = None):
        data = self._request("POST", "/api/rooms/join", {
            "room_code": room_code.strip().upper(),
            "member_name": member_name, "stream_path": stream_path,
            "device_id": device_id, "member_token": member_token,
        })
        self.member_token = data.get("member_token", "")
        return data

    def by_code(self, room_code: str):
        code = urllib.parse.quote(room_code.strip().upper(), safe="")
        return self._request("GET", f"/api/rooms/by-code/{code}")

    def state(self):
        return self._request("GET", "/api/rooms/state", authenticated=True)

    def heartbeat(self):
        return self._request("POST", "/api/rooms/heartbeat", authenticated=True)

    def leave(self):
        return self._request("POST", "/api/rooms/leave", authenticated=True)

    def clear_token(self):
        self.member_token = ""
