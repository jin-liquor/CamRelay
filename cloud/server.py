#!/usr/bin/env python3
"""CamRelay 控制服务 —— 观看端远程唤醒发送端开播。

为什么需要它：
    摄像头那台机器通常在内网/NAT 后面，观看端根本连不进去。
    所以由发送端**主动轮询**云端，观看端只负责往云端投一条命令。
    发送端看到命令就自己开始录制+推流，观看端再去 MediaMTX 拉流。

依赖：只用 Python 标准库（服务器没有 pip，装不了 fastapi/flask）。

鉴权：
    观看端（触发/停止）：HTTP Basic  view:<观看密码>
    发送端（轮询/回报）：HTTP Basic  pub:<推流密码>
    两套账号密码与 MediaMTX 完全一致，ServerKey 里已经带了。

接口：
    POST /api/v1/trigger   {camcode, duration_min, push}   观看端发起
    POST /api/v1/stop      {camcode, stop_record, stop_push} 观看端停止
    GET  /api/v1/poll?camcode=XXXX&wait=20                 发送端长轮询取命令
    POST /api/v1/ack       {camcode, cmd_id, stage, detail, push} 发送端回报
    GET  /api/v1/state?camcode=XXXX                        双方查询状态
    GET  /healthz
"""
from __future__ import annotations

import base64
import json
import os
import signal
import ssl
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs, unquote

try:
    from cloud.rooms import RoomError, RoomStore
except ImportError:  # 允许 systemd 直接执行 /opt/camrelay-control/server.py
    from rooms import RoomError, RoomStore

# --------------------------------------------------------------------------- #
CONFIG = {
    "listen": os.environ.get("CR_LISTEN", "0.0.0.0:8443"),
    "tls_cert": os.environ.get("CR_TLS_CERT", ""),
    "tls_key": os.environ.get("CR_TLS_KEY", ""),
    "state_file": os.environ.get("CR_STATE", "/opt/camrelay-control/state.json"),
    "rooms_state_file": os.environ.get("CR_ROOM_STATE", "/opt/camrelay-control/rooms.json"),
    # 观看端账号 —— 允许触发/停止
    "view_auth": os.environ.get("CR_VIEW_AUTH", "view:CHANGE_ME"),
    # 发送端账号 —— 允许轮询/回报
    "pub_auth": os.environ.get("CR_PUB_AUTH", "pub:CHANGE_ME"),
    # 单次直播默认上限（分钟），客户端可以覆盖，但有硬上限
    "default_minutes": int(os.environ.get("CR_DEFAULT_MIN", "30")),
    "max_minutes": int(os.environ.get("CR_MAX_MIN", "180")),
    # 命令多久没人取就作废
    "cmd_ttl": int(os.environ.get("CR_CMD_TTL", "120")),
    # 发送端在「采集/直播」状态下多久没回报就判定失联
    "live_timeout": int(os.environ.get("CR_LIVE_TIMEOUT", "90")),
}

_lock = threading.Lock()
# camcode -> {"cmd": {...}|None, "state": {...}}
_cam: dict[str, dict] = {}
_rooms = RoomStore(CONFIG["rooms_state_file"])


def _now() -> float:
    return time.time()


def _load() -> None:
    p = Path(CONFIG["state_file"])
    if not p.is_file():
        return
    try:
        data = json.loads(p.read_text("utf-8"))
        _cam.update(data.get("cam", {}))
    except Exception:
        pass


def _save() -> None:
    p = Path(CONFIG["state_file"])
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cam": _cam}, ensure_ascii=False), "utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def _slot(camcode: str) -> dict:
    return _cam.setdefault(camcode, {"cmd": None, "state": {}})


def _log(msg: str) -> None:
    print(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}", flush=True)


def _as_bool(value, default: bool) -> bool:
    """宽松解析 JSON 里的布尔：老客户端/手写 curl 可能传 "false"、0、"0"。

    不能直接用 ``bool("false")`` —— 那是 True，会让「只停推流」变成全停。
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    if isinstance(value, str):
        v = value.strip().lower()
        if v in ("1", "true", "yes", "on"):
            return True
        if v in ("0", "false", "no", "off", ""):
            return False
    return default


def _stop_flags(body: dict) -> tuple[bool, bool]:
    """解析 /api/v1/stop 的停止语义，返回 (stop_record, stop_push)。

    * 只传 stop_push=True -> 仅关推流，录制继续；
    * stop_record=True     -> 全停（推流必然一起停）；
    * 两个都不传（老客户端）-> 全停，向后兼容；
    * 只传 stop_record=False 且没传 stop_push -> 视为只关推流（意图明确）。
    """
    has_record = "stop_record" in body
    has_push = "stop_push" in body
    if not has_record and not has_push:
        return True, True                      # 旧客户端：全停
    stop_record = _as_bool(body.get("stop_record"), False) if has_record else False
    stop_push = _as_bool(body.get("stop_push"), False) if has_push else False
    if stop_record:
        # 停录制必然连带停推流：录制进程就是推流进程
        return True, True
    if not has_push:
        # 只说了「不停录制」——那就是只想停推流
        return False, True
    if not stop_push:
        # 两个都 False：什么都不用做，但仍回一条命令让发送端回报当前状态
        return False, False
    return False, True


# --------------------------------------------------------------------------- #
# 观看人数（reader 数）查询
# --------------------------------------------------------------------------- #
# 与 path 的路由一致：camcode 归一化后就是 MediaMTX 里的 path 名（小写）
# 前缀 live/。见 rooms.py 的 MEDIA_PATH_PREFIX。
_MAX_READERS_FALLBACK = int(os.environ.get("CR_MAX_READERS", "4"))


def _reader_info(camcode: str) -> tuple[int, int]:
    """返回 (当前观看人数, 并发上限)。

    尽量复用 rooms 里带缓存的查询，避免每个 /state 都同步打一次管理 API。
    查不到就返回 (0, 上限)，绝不编造——客户端看到 0 与满员判定会自然
    退回到「按 400 判断」的老路径。
    """
    cam = (camcode or "").strip().upper()
    if not cam:
        return 0, _MAX_READERS_FALLBACK
    try:
        readers = _rooms.reader_count(cam.lower())
    except Exception:      # noqa: BLE001 管理 API 出问题绝不能影响 /state
        readers = 0
    capacity = _rooms.max_readers() if hasattr(_rooms, "max_readers") \
        else _MAX_READERS_FALLBACK
    try:
        capacity = int(capacity)
    except (TypeError, ValueError):
        capacity = _MAX_READERS_FALLBACK
    return max(0, int(readers)), max(0, capacity)


# --------------------------------------------------------------------------- #
class Handler(BaseHTTPRequestHandler):
    server_version = "CamRelayControl/1.0"
    protocol_version = "HTTP/1.1"

    # --- 工具 ---------------------------------------------------------- #
    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = 0
        if n <= 0 or n > 1_000_000:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _reply(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _role(self) -> str | None:
        """返回 'view' / 'pub' / None。"""
        h = self.headers.get("Authorization") or ""
        if not h.startswith("Basic "):
            return None
        try:
            raw = base64.b64decode(h[6:]).decode("utf-8", "replace")
        except Exception:
            return None
        if raw == CONFIG["view_auth"]:
            return "view"
        if raw == CONFIG["pub_auth"]:
            return "pub"
        return None

    def _need(self, role: str) -> bool:
        got = self._role()
        if got is None:
            self._reply(401, {"error": "authentication required"})
            return False
        # 账号互相独立：view 只能做观看端的事，pub 只能做发送端的事
        if role == "view" and got != "view":
            self._reply(403, {"error": "wrong role"})
            return False
        if role == "pub" and got != "pub":
            self._reply(403, {"error": "wrong role"})
            return False
        return True

    def _room_error(self, exc: RoomError) -> None:
        self._reply(exc.status, {
            "ok": False, "error": exc.code, "message": exc.message,
        })

    def _room_token(self) -> str:
        return self.headers.get("X-Member-Token", "")

    def log_message(self, fmt, *args):    # 别把每个请求都刷进 journal
        return

    # --- 路由 ---------------------------------------------------------- #
    def do_GET(self) -> None:
        u = urlparse(self.path)
        q = parse_qs(u.query)
        path = u.path.rstrip("/") or "/"

        if path.startswith("/api/rooms/by-code/"):
            code = unquote(path.rsplit("/", 1)[-1])
            try:
                self._reply(200, _rooms.by_code(code))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/api/rooms/state":
            try:
                self._reply(200, _rooms.state(self._room_token()))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/healthz":
            self._reply(200, {"ok": True, "ts": _now()})
            return

        if path == "/api/v1/poll":
            if not self._need("pub"):
                return
            cam = (q.get("camcode") or [""])[0].strip().upper()
            if not cam:
                self._reply(400, {"error": "camcode required"})
                return
            wait = 0.0
            try:
                wait = min(float((q.get("wait") or ["0"])[0]), 25.0)
            except ValueError:
                pass
            self._poll(cam, wait)
            return

        if path == "/api/v1/state":
            # 双方都要能查，任一身份都行
            if self._role() is None:
                self._reply(401, {"error": "authentication required"})
                return
            cam = (q.get("camcode") or [""])[0].strip().upper()
            if not cam:
                self._reply(400, {"error": "camcode required"})
                return
            with _lock:
                slot = _slot(cam)
                st = dict(slot["state"])
                now = _now()
                # 发送端只在关键时刻 ack。如果它回报完 starting 就崩了/断电了，
                # 云端会一直显示「正在采集」，观看端便傻乎乎去拉一个不存在的
                # 流，然后 404 刷屏。所以按心跳超时把状态降级成 error。
                if st.get("phase") in ("starting", "live", "dispatching"):
                    ts = float(st.get("ts") or st.get("since") or 0)
                    if ts and now - ts > CONFIG["live_timeout"]:
                        st["phase"] = "error"
                        st["detail"] = "摄像头已失联（可能关机/断网/程序退出）"
                        slot["state"] = dict(st)
                        _save()
                out = {"camcode": cam, "state": st,
                       "pending": bool(slot["cmd"]), "now": now}
                # ---- 观看人数信息 -------------------------------------------------
                # 客户端最需要区分的是：「我连不上是因为人满了，还是网络/对方没推」。
                # 之前它只能拿到 400，分不清；这里把 MediaMTX 的 readerCount 与
                # 配置的 maxReaders 一起给出，客户端就能自己判断并给出准确提示。
                # 注意：这一切在锁外查（管理 API 有网络往返），避免阻塞写路径。
            readers, capacity = _reader_info(cam)
            out["readers"] = readers
            out["max_readers"] = capacity
            out["readers_full"] = bool(capacity and readers >= capacity)
            self._reply(200, out)
            return

        self._reply(404, {"error": "not found"})

    def do_POST(self) -> None:
        u = urlparse(self.path)
        path = u.path.rstrip("/") or "/"
        body = self._body()

        if path == "/api/rooms/create":
            try:
                self._reply(200, _rooms.create(body))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/api/rooms/join":
            try:
                self._reply(200, _rooms.join(body))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/api/rooms/leave":
            try:
                self._reply(200, _rooms.leave(self._room_token()))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/api/rooms/heartbeat":
            try:
                self._reply(200, _rooms.heartbeat(self._room_token()))
            except RoomError as exc:
                self._room_error(exc)
            return

        if path == "/api/v1/trigger":
            if not self._need("view"):
                return
            cam = str(body.get("camcode") or "").strip().upper()
            if not cam:
                self._reply(400, {"error": "camcode required"})
                return
            minutes = body.get("duration_min", CONFIG["default_minutes"])
            try:
                minutes = int(minutes)
            except (TypeError, ValueError):
                minutes = CONFIG["default_minutes"]
            minutes = max(1, min(minutes, CONFIG["max_minutes"]))
            push = bool(body.get("push", True))
            cmd = {
                "cmd_id": uuid.uuid4().hex[:12],
                "action": "start",
                "duration_min": minutes,
                "push": push,
                "issued_at": _now(),
                "expires_at": _now() + CONFIG["cmd_ttl"],
            }
            with _lock:
                slot = _slot(cam)
                slot["cmd"] = cmd
                slot["state"] = {
                    "phase": "requested", "cmd_id": cmd["cmd_id"],
                    "duration_min": minutes, "since": _now(), "detail": "",
                    "push": push,
                }
                _save()
            _log(f"trigger {cam} {minutes}min push={push} id={cmd['cmd_id']}")
            self._reply(200, {"ok": True, "cmd": cmd})
            return

        if path == "/api/v1/stop":
            if not self._need("view"):
                return
            cam = str(body.get("camcode") or "").strip().upper()
            if not cam:
                self._reply(400, {"error": "camcode required"})
                return
            # 停止语义（与发送端 Recorder.set_push / gui._apply_remote_command 对齐）：
            #   stop_push=True,  stop_record=False -> 只关推流，录制继续
            #   stop_record=True                    -> 全停（推流随录制一起停）
            #   缺省（老客户端只传 camcode）        -> 等价全停，保持向后兼容
            stop_record, stop_push = _stop_flags(body)
            cmd = {"cmd_id": uuid.uuid4().hex[:12], "action": "stop",
                   "stop_record": stop_record, "stop_push": stop_push,
                   "issued_at": _now(), "expires_at": _now() + CONFIG["cmd_ttl"]}
            with _lock:
                slot = _slot(cam)
                slot["cmd"] = cmd
                slot["state"] = {"phase": "stopping", "cmd_id": cmd["cmd_id"],
                                 "since": _now(), "detail": ""}
                _save()
            _log(f"stop {cam} record={stop_record} push={stop_push} "
                 f"id={cmd['cmd_id']}")
            self._reply(200, {"ok": True, "cmd": cmd})
            return

        if path == "/api/v1/ack":
            if not self._need("pub"):
                return
            cam = str(body.get("camcode") or "").strip().upper()
            if not cam:
                self._reply(400, {"error": "camcode required"})
                return
            stage = str(body.get("stage") or "")
            detail = str(body.get("detail") or "")
            with _lock:
                slot = _slot(cam)
                st = slot["state"]
                st["phase"] = stage
                st["detail"] = detail
                st["ts"] = _now()
                # 推流状态：发送端回报了才更新，没回报就沿用上次的值
                if "push" in body:
                    st["push"] = bool(body.get("push"))
                if body.get("cmd_id"):
                    st["cmd_id"] = str(body["cmd_id"])
                _save()
            _log(f"ack {cam} stage={stage} push={st.get('push')} "
                 f"detail={detail[:80]}")
            self._reply(200, {"ok": True})
            return

        self._reply(404, {"error": "not found"})

    # --- 长轮询 -------------------------------------------------------- #
    def _poll(self, cam: str, wait: float) -> None:
        """有命令立刻返回；没有就挂住最多 wait 秒。"""
        deadline = _now() + wait
        while True:
            with _lock:
                slot = _slot(cam)
                cmd = slot["cmd"]
                if cmd:
                    if cmd["expires_at"] < _now():
                        slot["cmd"] = None
                        _save()
                        cmd = None
                if cmd:
                    slot["cmd"] = None          # 取走即消费，避免重复开播
                    slot["state"] = {"phase": "dispatching",
                                     "cmd_id": cmd["cmd_id"], "since": _now(),
                                     "detail": ""}
                    _save()
                    self._reply(200, {"cmd": cmd, "now": _now()})
                    return
            if _now() >= deadline:
                self._reply(200, {"cmd": None, "now": _now()})
                return
            time.sleep(0.25)


# --------------------------------------------------------------------------- #
def main() -> None:
    _load()
    host, _, port = CONFIG["listen"].rpartition(":")
    srv = ThreadingHTTPServer((host or "0.0.0.0", int(port)), Handler)
    srv.daemon_threads = True
    cert_path = CONFIG["tls_cert"]
    key_path = CONFIG["tls_key"]
    use_tls = bool(cert_path and key_path)
    if use_tls:
        tls_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls_context.load_cert_chain(certfile=cert_path, keyfile=key_path)
        srv.socket = tls_context.wrap_socket(srv.socket, server_side=True)
    else:
        _log("WARNING: TLS is disabled; Basic credentials and control traffic are sent in plaintext HTTP. "
             "Set both CR_TLS_CERT and CR_TLS_KEY to enable HTTPS.")

    def bye(*_a):
        _log("shutting down")
        _save()
        threading.Thread(target=srv.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)

    scheme = "https" if use_tls else "http"
    _log(f"listening on {scheme}://{CONFIG['listen']}  "
         f"default={CONFIG['default_minutes']}min max={CONFIG['max_minutes']}min")
    srv.serve_forever()
    _log("stopped")


if __name__ == "__main__":
    main()
