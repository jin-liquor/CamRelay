"""聊天室 MVP 房间状态与接口业务逻辑。

该模块只负责房间名册、token、生命周期和持久化，不接触 MediaMTX 媒体面。
"""
from __future__ import annotations

import copy
import json
import os
import secrets
import string
import threading
import time
import urllib.request
from pathlib import Path
from urllib.parse import quote


MEDIA_PATH_PREFIX = "live/"
DEFAULT_READ_LATENCY = 200
# MediaMTX 管理 API（本机回环，用于判断某个 path 上是否真的有人在推流）。
MTX_API = os.environ.get("CR_MTX_API", "http://127.0.0.1:9997").rstrip("/")
# ``_path_online`` 的结果缓存多久（秒）。
# 每次 /state、/heartbeat 都要为房间内每个成员查一次管理 API；多人观看时
# 这两条接口是高频的，同步逐个查询会把请求线程拖住。0.8 秒足以让同一批
# 请求复用一次结果，又短到不会让「刚开播」多等一拍。
MTX_CACHE_TTL = 0.8


class RoomError(Exception):
    """可直接映射到聊天室 API 响应的业务错误。"""

    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


class PersistError(RoomError):
    def __init__(self):
        super().__init__(500, "persist_failed", "房间状态保存失败，请稍后重试")


class RoomStore:
    """ThreadingHTTPServer 共用的房间存储。

    所有读写都在同一把锁内完成；更新失败时恢复内存快照，避免返回失败后
    内存状态与磁盘状态分叉。
    """

    ROOM_TTL = 24 * 60 * 60
    ONLINE_TTL = 30
    VISIBLE_TTL = 5 * 60
    MTX_API = MTX_API
    CODE_ALPHABET = string.ascii_uppercase + string.digits

    def __init__(self, state_file: str | os.PathLike[str], *, now=None):
        self.state_file = Path(state_file)
        self._now_fn = now or time.time
        self._lock = threading.RLock()
        self._rooms: dict[str, dict] = {}
        # path -> (查询时刻, 是否在线, 观看人数)。见 _path_probe 的缓存说明。
        self._online_cache: dict[str, tuple[float, bool, int]] = {}
        self._online_lock = threading.Lock()
        self._load()

    def _now(self) -> int:
        return int(self._now_fn())

    def _load(self) -> None:
        if not self.state_file.is_file():
            return
        try:
            data = json.loads(self.state_file.read_text("utf-8"))
            if not isinstance(data, dict):
                raise ValueError("invalid room state")
            rooms = data.get("rooms", {})
            if isinstance(rooms, dict):
                self._rooms = rooms
        except (OSError, ValueError, TypeError):
            # 与现有服务启动行为一致：坏状态文件不阻止服务启动；后续新状态会覆盖它。
            self._rooms = {}

    def _save_locked(self) -> None:
        tmp = self.state_file.with_name(self.state_file.name + ".tmp")
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps({"rooms": self._rooms}, ensure_ascii=False, separators=(",", ":")),
                "utf-8",
            )
            os.replace(tmp, self.state_file)
        except (OSError, TypeError, ValueError):
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            raise PersistError()

    def _transaction_locked(self, operation):
        before = copy.deepcopy(self._rooms)
        try:
            result = operation()
            self._save_locked()
            return result
        except Exception:
            self._rooms = before
            raise

    def _cleanup_locked(self, now: int) -> None:
        expired = [rid for rid, room in self._rooms.items()
                   if int(room.get("expires_at", 0)) <= now]
        if not expired:
            return
        before = copy.deepcopy(self._rooms)
        for room_id in expired:
            self._rooms.pop(room_id, None)
        try:
            self._save_locked()
        except PersistError:
            self._rooms = before
            raise

    def _room_by_code_locked(self, room_code: str) -> tuple[str, dict] | None:
        for room_id, room in self._rooms.items():
            if room.get("room_code") == room_code:
                return room_id, room
        return None

    @staticmethod
    def _text(value, field: str, minimum: int, maximum: int, *, required=False) -> str:
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise RoomError(400, "invalid_request", f"{field}格式不正确")
        value = value.strip()
        if required and not value:
            raise RoomError(400, "invalid_request", f"缺少{field}")
        if value and not minimum <= len(value) <= maximum:
            raise RoomError(400, "invalid_request", f"{field}长度必须为{minimum}-{maximum}个字符")
        return value

    @classmethod
    def _optional_text(cls, value, field: str, maximum: int) -> str:
        if value in (None, ""):
            return ""
        return cls._text(value, field, 1, maximum)

    def _new_code_locked(self) -> str:
        for _ in range(100):
            code = "".join(secrets.choice(self.CODE_ALPHABET) for _ in range(6))
            if self._room_by_code_locked(code) is None:
                return code
        raise PersistError()

    @staticmethod
    def _new_id(prefix: str) -> str:
        return prefix + secrets.token_hex(8)

    def _read_credentials(self, protocol: str) -> tuple[str, str, str]:
        credentials_path = Path(os.environ.get("CR_CREDENTIALS", "/opt/camrelay-control/credentials.json"))
        credentials = None
        try:
            data = json.loads(credentials_path.read_text("utf-8"))
            if isinstance(data, dict):
                credentials = data
        except (OSError, ValueError, TypeError):
            pass

        if credentials is None:
            raw_auth = os.environ.get("CR_VIEW_AUTH", "")
            view_user, separator, view_pw = raw_auth.partition(":")
            credentials = {
                "view_user": view_user if separator else "",
                "view_pw": view_pw if separator else "",
                "srt_read_pass": os.environ.get("CR_SRT_READ_PASS", ""),
            }

        view_user = str(credentials.get("view_user") or "")
        view_pw = str(credentials.get("view_pw") or "")
        srt_read_pass = str(credentials.get("srt_read_pass") or "")
        if not view_user or not view_pw or (protocol == "srt" and not srt_read_pass):
            raise RoomError(
                500, "media_credentials_unavailable",
                "服务端缺少有效的 MediaMTX 观看凭据配置",
            )
        return view_user, view_pw, srt_read_pass

    def _read_url(self, stream_path: str) -> str:
        if not stream_path:
            return ""
        # 部署时用环境变量 CR_PUBLIC_HOST 指定公网地址，源码里不写死任何
        # 具体部署。留空则回退到配置文件里的值；仍为空就明确报错，
        # 免得拼出 "srt://:8890" 这种看似正常、实际连不上的地址。
        host = os.environ.get("CR_PUBLIC_HOST", "").strip()
        if not host:
            raise RoomError(500, "public_host_missing",
                            "服务端未配置公网地址：请设置环境变量 CR_PUBLIC_HOST")
        protocol = os.environ.get("CR_READ_PROTOCOL", "srt").strip().lower()
        view_user, view_pw, srt_read_pass = self._read_credentials(protocol)
        media_path = f"{MEDIA_PATH_PREFIX}{stream_path}"
        if protocol == "srt":
            latency = os.environ.get("CR_SRT_READ_LATENCY", str(DEFAULT_READ_LATENCY))
            stream_id = f"read:{media_path}:{view_user}:{view_pw}"
            query = (
                f"mode=caller&streamid={quote(stream_id, safe=':/')}"
                f"&pkt_size=1316&latency={latency}&timeout=8000000"
                f"&passphrase={quote(srt_read_pass, safe='')}&pbkeylen=32"
            )
            return f"srt://{host}:8890?{query}"
        if protocol in ("rtsp", "rtsp+tcp"):
            auth = f"{quote(view_user, safe='')}:{quote(view_pw, safe='')}@"
            return f"rtsp://{auth}{host}:8554/{quote(media_path, safe='/')}"
        raise RoomError(500, "invalid_read_protocol", "服务端读取协议配置无效")

    def _refresh_expiry_locked(self, room: dict, now: int) -> None:
        room["last_activity"] = now
        room["expires_at"] = now + self.ROOM_TTL

    def _room_summary(self, room_id: str, room: dict) -> dict:
        return {
            "room_id": room_id,
            "room_code": room["room_code"],
            "name": room["name"],
            "max_members": room["max_members"],
            "expires_at": room["expires_at"],
        }

    def _path_online(self, stream_path: str) -> bool:
        """问 MediaMTX 这个 path 上现在到底有没有人在推流。

        客户端只看 read_url 是分不清"填了路径"和"真的在推"的 —— 于是
        对方没推流时它会拿着一个必然失败的地址反复重连、把日志刷满。
        这里直接查一次管理 API，拿不到（未配置/超时）就返回 False，
        让客户端把这一路当作"未推流"而不是"连不上"。

        为什么要缓存
        ----------
        ``_members_view`` 会为房间内每个成员查一次，而 /state 与 /heartbeat
        是观看端每秒级的请求。若每次都同步打管理 API，一路卡顿（管理 API
        与媒体面共用一个进程）就会连带把接口拖慢，表现为"多个人看就卡"。
        这里加 ``MTX_CACHE_TTL`` 的短 TTL 缓存：同一批请求只查一次，
        延迟感知不到，请求线程不再被阻塞。

        ``CR_MTX_CACHE_TTL=0`` 可关闭缓存（排查"刚开播却不显示在推流"时用）。
        """
        return self._path_probe(stream_path)[0]

    def reader_count(self, stream_path: str) -> int:
        """这个 path 当前有几个观看者（reader）。

        和 ``_path_online`` 共用同一次管理 API 查询与同一份缓存 —— 客户端
        拿它就能区分「人数已满」和「网络问题」，不必再靠猜 400 的含义。
        查不到（未配置/超时）返回 0，而不是编一个数。
        """
        return self._path_probe(stream_path)[1]

    @staticmethod
    def max_readers() -> int:
        """并发观看上限（与 mediamtx.yml 的 pathDefaults.maxReaders 对应）。

        从环境变量读，默认 4 —— 与服务器实际配置保持一致。管理 API 的
        path 配置里也能读到，但那条路径要发 HTTP 请求，这里只需要一个
        静态值给客户端做判断，所以用配置项更轻。
        """
        raw = os.environ.get("CR_MAX_READERS", "4")
        try:
            return max(0, int(raw))
        except (TypeError, ValueError):
            return 4

    def _path_probe(self, stream_path: str) -> tuple[bool, int]:
        """一次查询拿回 (是否在推流, 观看人数)；带 TTL 缓存。"""
        if not stream_path:
            return False, 0
        if not self.MTX_API:
            # 没配置管理 API（例如单元测试或精简部署）时不阻塞请求。
            return False, 0
        ttl = self._cache_ttl()
        now = time.monotonic()
        if ttl > 0:
            with self._online_lock:
                hit = self._online_cache.get(stream_path)
            if hit is not None and now - hit[0] < ttl:
                return hit[1], hit[2]
        online, readers = self._query_probe(stream_path)
        if ttl > 0:
            with self._online_lock:
                # 顺手丢掉过期项，避免路径多了以后无界增长
                if len(self._online_cache) > 512:
                    self._online_cache.clear()
                self._online_cache[stream_path] = (now, online, readers)
        return online, readers

    @staticmethod
    def _cache_ttl() -> float:
        raw = os.environ.get("CR_MTX_CACHE_TTL")
        if raw is None or raw == "":
            return MTX_CACHE_TTL
        try:
            return max(0.0, float(raw))
        except ValueError:
            return MTX_CACHE_TTL

    def _query_online(self, stream_path: str) -> bool:
        """真正查询一次管理 API；任何失败都按「未推流」处理。"""
        return self._query_probe(stream_path)[0]

    def _query_probe(self, stream_path: str) -> tuple[bool, int]:
        """真正查一次管理 API，返回 (online, readerCount)。

        readerCount 是 MediaMTX 自己维护的当前读者数。它正好回答了客户端
        最想知道的事：「我连不上，是因为人满了，还是因为网络/对方没推」。
        """
        url = f"{self.MTX_API}/v3/paths/get/{quote('live/' + stream_path, safe='')}"
        try:
            req = urllib.request.Request(url)
            api_user = os.environ.get("CR_MTX_API_USER", "")
            if api_user:
                import base64
                token = base64.b64encode(api_user.encode()).decode()
                req.add_header("Authorization", f"Basic {token}")
            # 超时要短：这是每个请求都会走的路径，不能让它拖慢接口。
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception:  # noqa: BLE001
            return False, 0
        online = bool(data.get("online")) and bool(data.get("available", True))
        try:
            readers = int(data.get("readerCount") or 0)
        except (TypeError, ValueError):
            readers = 0
        return online, max(0, readers)

    def _members_view(self, room: dict, now: int) -> list[dict]:
        members = []
        # VISIBLE_TTL 只保留未主动离开的失联成员；leave() 会从 room['members'] 立即删除。
        for member in sorted(room["members"].values(), key=lambda item: item["joined_at"]):
            last_seen = int(member.get("last_seen", 0))
            if now - last_seen > self.VISIBLE_TTL:
                continue
            stream_path = member.get("stream_path", "")
            online = now - last_seen <= self.ONLINE_TTL
            streaming = online and self._path_online(stream_path)
            members.append({
                "member_id": member["member_id"],
                "name": member["name"],
                "stream_path": stream_path,
                # 没在推流就不给地址，客户端自然不会去连一个空的 path。
                "read_url": self._read_url(stream_path) if streaming else "",
                "online": online,
                "streaming": streaming,
            })
        return members

    def _find_token_locked(self, token: str) -> tuple[str, dict, dict] | None:
        for room_id, room in self._rooms.items():
            for member in room["members"].values():
                if secrets.compare_digest(member.get("member_token", ""), token):
                    return room_id, room, member
        return None

    def _require_token_locked(self, token: str, now: int):
        if not isinstance(token, str) or not token:
            raise RoomError(401, "invalid_token", "成员 token 无效或缺失")
        found = self._find_token_locked(token)
        if found is None:
            raise RoomError(401, "invalid_token", "成员 token 无效或成员已被移除")
        room_id, room, member = found
        if int(room.get("expires_at", 0)) <= now:
            raise RoomError(401, "invalid_token", "成员 token 无效或房间已过期")
        return room_id, room, member

    def create(self, payload: dict) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        name = self._text(payload.get("name"), "房间名", 1, 32, required=True)
        member_name = self._text(payload.get("member_name") or "房主", "成员名", 1, 24, required=True)
        stream_path = self._optional_text(payload.get("stream_path"), "推流路径", 256)
        max_members = payload.get("max_members", 4)
        if isinstance(max_members, bool) or not isinstance(max_members, int) or not 2 <= max_members <= 8:
            raise RoomError(400, "invalid_request", "成员上限必须是2到8之间的整数")
        device_id = self._optional_text(payload.get("device_id"), "设备标识", 128)
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)

            def operation():
                room_id = self._new_id("r_")
                member_id = self._new_id("m_")
                member_token = secrets.token_hex(16)
                room_code = self._new_code_locked()
                member = {
                    "member_id": member_id, "name": member_name,
                    "stream_path": stream_path, "device_id": device_id,
                    "member_token": member_token, "last_seen": now,
                    "joined_at": now,
                }
                self._rooms[room_id] = {
                    "room_code": room_code, "name": name,
                    "host_member_id": member_id, "max_members": max_members,
                    "created_at": now, "last_activity": now,
                    "expires_at": now + self.ROOM_TTL,
                    "members": {member_id: member},
                }
                response = self._join_response(room_id, self._rooms[room_id], member)
                response["room_code"] = room_code
                return response

            return self._transaction_locked(operation)

    def _join_response(self, room_id: str, room: dict, member: dict) -> dict:
        # 直接带上成员列表，客户端拿到响应就能渲染，不用再补一次 /state
        # （那是"加入房间很久才连上"的一半原因）。
        return {
            "ok": True,
            "room_id": room_id,
            "room_code": room["room_code"],
            "member_id": member["member_id"],
            "self_member_id": member["member_id"],
            "member_token": member["member_token"],
            "room": {"name": room["name"], "max_members": room["max_members"]},
            "members": self._members_view(room, self._now()),
            "expires_at": room["expires_at"],
        }

    def join(self, payload: dict) -> dict:
        payload = payload if isinstance(payload, dict) else {}
        room_code = self._text(payload.get("room_code"), "房间码", 6, 6, required=True).upper()
        if any(ch not in self.CODE_ALPHABET for ch in room_code):
            raise RoomError(400, "invalid_request", "房间码格式不正确")
        member_name = self._text(payload.get("member_name"), "成员名", 1, 24, required=True)
        stream_path = self._optional_text(payload.get("stream_path"), "推流路径", 256)
        device_id = self._optional_text(payload.get("device_id"), "设备标识", 128)
        supplied_token = payload.get("member_token")
        if supplied_token is not None and not isinstance(supplied_token, str):
            raise RoomError(400, "invalid_request", "member_token格式不正确")
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)
            found = self._room_by_code_locked(room_code)
            if found is None:
                raise RoomError(404, "room_not_found", "房间不存在或已过期")
            room_id, room = found

            def operation():
                member = None
                if supplied_token:
                    token_found = self._find_token_locked(supplied_token)
                    if token_found and token_found[0] == room_id:
                        member = token_found[2]
                        member["member_token"] = supplied_token
                if member is None and device_id:
                    for candidate in room["members"].values():
                        if candidate.get("device_id") == device_id:
                            member = candidate
                            member["member_token"] = secrets.token_hex(16)
                            break
                if member is None:
                    if len(room["members"]) >= room["max_members"]:
                        raise RoomError(409, "room_full", "房间成员已满")
                    member = {
                        "member_id": self._new_id("m_"),
                        "name": member_name,
                        "stream_path": stream_path,
                        "device_id": device_id,
                        "member_token": secrets.token_hex(16),
                        "last_seen": now,
                        "joined_at": now,
                    }
                    room["members"][member["member_id"]] = member
                member["name"] = member_name
                member["stream_path"] = stream_path
                member["last_seen"] = now
                self._refresh_expiry_locked(room, now)
                return self._join_response(room_id, room, member)

            return self._transaction_locked(operation)

    def by_code(self, room_code: str) -> dict:
        room_code = str(room_code or "").strip().upper()
        if len(room_code) != 6 or any(ch not in self.CODE_ALPHABET for ch in room_code):
            raise RoomError(404, "room_not_found", "房间不存在或已过期")
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)
            found = self._room_by_code_locked(room_code)
            if found is None:
                raise RoomError(404, "room_not_found", "房间不存在或已过期")
            _, room = found
            return {"ok": True, "exists": True, "name": room["name"],
                    "member_count": len(room["members"]), "max_members": room["max_members"]}

    def state(self, token: str) -> dict:
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)
            room_id, room, member = self._require_token_locked(token, now)
            def operation():
                member["last_seen"] = now
                self._refresh_expiry_locked(room, now)
                return {
                    "ok": True,
                    "room": self._room_summary(room_id, room),
                    "self_member_id": member["member_id"],
                    "members": self._members_view(room, now),
                }

            return self._transaction_locked(operation)

    def heartbeat(self, token: str) -> dict:
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)
            _, room, member = self._require_token_locked(token, now)
            def operation():
                member["last_seen"] = now
                self._refresh_expiry_locked(room, now)
                return {
                    "ok": True, "members": self._members_view(room, now),
                }

            return self._transaction_locked(operation)

    def leave(self, token: str) -> dict:
        now = self._now()
        with self._lock:
            self._cleanup_locked(now)
            room_id, room, member = self._require_token_locked(token, now)

            def operation():
                member_id = member["member_id"]
                room["members"].pop(member_id, None)
                if room.get("host_member_id") == member_id:
                    candidates = [m for m in room["members"].values()
                                  if now - int(m.get("last_seen", 0)) <= self.ONLINE_TTL]
                    if candidates:
                        room["host_member_id"] = min(candidates, key=lambda m: m["joined_at"])["member_id"]
                    else:
                        self._rooms.pop(room_id, None)
                return {"ok": True}

            return self._transaction_locked(operation)

    def count(self, room_code: str) -> int:
        """测试和诊断辅助，不暴露给 HTTP 接口。"""
        with self._lock:
            found = self._room_by_code_locked(room_code)
            return len(found[1]["members"]) if found else 0
