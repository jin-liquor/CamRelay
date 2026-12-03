import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlparse
from urllib.request import Request, urlopen

import pytest

from cloud import server
from cloud.rooms import PersistError, RoomError, RoomStore


class Clock:
    def __init__(self, value=1_800_000_000):
        self.value = value

    def __call__(self):
        return self.value


@pytest.fixture(autouse=True)
def fake_media_credentials(monkeypatch, tmp_path):
    credentials = tmp_path / "credentials.json"
    credentials.write_text(json.dumps({
        "view_user": "fake-view",
        "view_pw": "fake-view-password",
        "srt_read_pass": "fake-srt-read-passphrase",
    }), "utf-8")
    monkeypatch.setenv("CR_CREDENTIALS", str(credentials))
    monkeypatch.setenv("CR_PUBLIC_HOST", "media.example.test")
    monkeypatch.setenv("CR_READ_PROTOCOL", "srt")


@pytest.fixture
def api(monkeypatch, tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    # 单元测试里不去真的问 MediaMTX；默认让所有 path 视为"在推流"，
    # 这样 read_url 才会生成，和旧断言保持一致。
    monkeypatch.setattr(type(store), "_path_online", lambda self, path: bool(path))
    monkeypatch.setattr(server, "_rooms", store)
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, store
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=2)


def call(base, path, *, method="GET", payload=None, token=None):
    headers = {}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-Member-Token"] = token
    request = Request(base + path, data=data, headers=headers, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def create_room(base, **overrides):
    payload = {"name": "客厅", "member_name": "房主", "stream_path": "cam-host"}
    payload.update(overrides)
    status, result = call(base, "/api/rooms/create", method="POST", payload=payload)
    assert status == 200
    return result


def test_create_join_and_state_api(api):
    base, _ = api
    created = create_room(base)
    assert created["room_code"]
    assert created["room"] == {"name": "客厅", "max_members": 4}
    status, joined = call(base, "/api/rooms/join", method="POST", payload={
        "room_code": created["room_code"], "member_name": "手机",
        "stream_path": "cam-phone", "device_id": "d_phone",
    })
    assert status == 200
    assert joined["room_id"] == created["room_id"]
    status, state = call(base, "/api/rooms/state", token=joined["member_token"])
    assert status == 200
    assert [member["name"] for member in state["members"]] == ["房主", "手机"]
    read_url = state["members"][1]["read_url"]
    assert read_url.startswith("srt://media.example.test:8890?")
    query = parse_qs(urlparse(read_url).query)
    assert query["streamid"] == ["read:live/cam-phone:fake-view:fake-view-password"]
    assert query["pkt_size"] == ["1316"]
    assert query["latency"] == ["200"]
    assert query["timeout"] == ["8000000"]
    assert query["passphrase"] == ["fake-srt-read-passphrase"]
    assert query["pbkeylen"] == ["32"]
    assert "member_token" not in state["members"][1]


def test_read_url_uses_rtsp_credentials_and_live_prefix(monkeypatch, tmp_path):
    monkeypatch.setenv("CR_READ_PROTOCOL", "rtsp")
    store = RoomStore(tmp_path / "rooms.json")
    url = store._read_url("cam-one")
    assert url == "rtsp://fake-view:fake-view-password@media.example.test:8554/live/cam-one"

    monkeypatch.setenv("CR_READ_PROTOCOL", "rtsp+tcp")
    assert store._read_url("cam-one") == url


def test_missing_media_credentials_returns_configuration_error(monkeypatch, tmp_path):
    monkeypatch.setenv("CR_CREDENTIALS", str(tmp_path / "missing.json"))
    monkeypatch.delenv("CR_VIEW_AUTH", raising=False)
    monkeypatch.delenv("CR_SRT_READ_PASS", raising=False)
    store = RoomStore(tmp_path / "rooms.json")

    with pytest.raises(RoomError) as exc:
        store._read_url("cam-one")
    assert exc.value.status == 500
    assert exc.value.code == "media_credentials_unavailable"


def test_leave_api_removes_member_from_other_member_state(api):
    base, _ = api
    created = create_room(base, member_name="房主")
    status, guest = call(base, "/api/rooms/join", method="POST", payload={
        "room_code": created["room_code"], "member_name": "离开者", "device_id": "d_guest",
    })
    assert status == 200

    status, result = call(base, "/api/rooms/leave", method="POST", token=guest["member_token"])
    assert status == 200
    assert result == {"ok": True}

    status, state = call(base, "/api/rooms/state", token=created["member_token"])
    assert status == 200
    assert len(state["members"]) == 1
    assert state["members"][0]["member_id"] == created["member_id"]


def test_full_room_rejects_new_member(api):
    base, _ = api
    created = create_room(base, max_members=2)
    call(base, "/api/rooms/join", method="POST", payload={
        "room_code": created["room_code"], "member_name": "手机",
    })
    status, result = call(base, "/api/rooms/join", method="POST", payload={
        "room_code": created["room_code"], "member_name": "平板",
    })
    assert status == 409
    assert result["error"] == "room_full"
    assert result["ok"] is False


def test_unknown_room_code_returns_404(api):
    base, _ = api
    status, result = call(base, "/api/rooms/by-code/NOPE00")
    assert status == 404
    assert result["error"] == "room_not_found"


def test_invalid_token_returns_401(api):
    base, _ = api
    status, result = call(base, "/api/rooms/state", token="not-a-token")
    assert status == 401
    assert result["error"] == "invalid_token"


def test_heartbeat_hides_member_after_five_minutes(tmp_path):
    clock = Clock()
    store = RoomStore(tmp_path / "rooms.json", now=clock)
    host = store.create({"name": "客厅"})
    guest = store.join({"room_code": host["room_code"], "member_name": "手机"})
    clock.value += 301
    heartbeat = store.heartbeat(host["member_token"])
    assert [item["member_id"] for item in heartbeat["members"]] == [host["member_id"]]
    assert heartbeat["members"][0]["online"] is True


def test_heartbeat_timeout_keeps_zombie_offline_then_hides_after_visible_ttl(tmp_path):
    clock = Clock()
    store = RoomStore(tmp_path / "rooms.json", now=clock)
    host = store.create({"name": "客厅", "member_name": "房主"})
    zombie = store.join({"room_code": host["room_code"], "member_name": "掉线设备"})

    clock.value += store.ONLINE_TTL + 1
    heartbeat = store.heartbeat(host["member_token"])
    zombie_view = next(item for item in heartbeat["members"]
                       if item["member_id"] == zombie["member_id"])
    assert zombie_view["online"] is False

    clock.value += store.VISIBLE_TTL
    hidden = store.heartbeat(host["member_token"])
    assert zombie["member_id"] not in {item["member_id"] for item in hidden["members"]}
    assert store.count(host["room_code"]) == 2


def test_concurrent_join_never_exceeds_room_capacity(tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    host = store.create({"name": "并发房", "max_members": 4})
    barrier = threading.Barrier(12)

    def join(index):
        barrier.wait()
        try:
            store.join({"room_code": host["room_code"], "member_name": f"成员{index}",
                        "device_id": f"device-{index}"})
            return "joined"
        except RoomError as exc:
            assert exc.code == "room_full"
            return "full"

    with ThreadPoolExecutor(max_workers=12) as pool:
        results = list(pool.map(join, range(12)))
    assert results.count("joined") == 3
    assert results.count("full") == 9
    assert store.count(host["room_code"]) == 4


def test_leave_removes_member_from_other_member_views_and_decrements_count(tmp_path):
    clock = Clock()
    store = RoomStore(tmp_path / "rooms.json", now=clock)
    host = store.create({"name": "客厅", "member_name": "房主"})
    guest = store.join({"room_code": host["room_code"], "member_name": "离开者", "device_id": "d_guest"})

    assert store.count(host["room_code"]) == 2
    assert store.leave(guest["member_token"]) == {"ok": True}

    state = store.state(host["member_token"])
    heartbeat = store.heartbeat(host["member_token"])
    assert [item["member_id"] for item in state["members"]] == [host["member_id"]]
    assert [item["member_id"] for item in heartbeat["members"]] == [host["member_id"]]
    assert len(state["members"]) == len(heartbeat["members"]) == 1
    assert store.count(host["room_code"]) == 1


def test_host_leave_transfers_to_oldest_online_member(tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    clock = Clock()
    store._now_fn = clock
    host = store.create({"name": "客厅"})
    guest = store.join({"room_code": host["room_code"], "member_name": "手机"})
    assert store.leave(host["member_token"]) == {"ok": True}
    state = store.state(guest["member_token"])
    assert state["self_member_id"] == guest["member_id"]
    assert state["room"]["room_id"] == host["room_id"]
    assert [member["member_id"] for member in state["members"]] == [guest["member_id"]]
    assert store.count(host["room_code"]) == 1
    assert store._rooms[host["room_id"]]["host_member_id"] == guest["member_id"]


def test_expired_room_is_lazily_removed(tmp_path):
    clock = Clock()
    store = RoomStore(tmp_path / "rooms.json", now=clock)
    created = store.create({"name": "临时房"})
    clock.value = created["expires_at"]
    with pytest.raises(RoomError) as exc:
        store.by_code(created["room_code"])
    assert exc.value.status == 404
    assert exc.value.code == "room_not_found"
    assert store.count(created["room_code"]) == 0


def test_persist_failure_returns_500(api, monkeypatch):
    base, store = api

    def fail_save():
        raise PersistError()

    monkeypatch.setattr(store, "_save_locked", fail_save)
    status, result = call(base, "/api/rooms/create", method="POST", payload={"name": "写盘失败"})
    assert status == 500
    assert result == {"ok": False, "error": "persist_failed", "message": "房间状态保存失败，请稍后重试"}
    assert store._rooms == {}


def test_device_id_rejoin_reuses_member_and_rotates_token(tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    host = store.create({"name": "客厅"})
    first = store.join({"room_code": host["room_code"], "member_name": "平板", "device_id": "d_same"})
    second = store.join({"room_code": host["room_code"], "member_name": "平板新装", "device_id": "d_same"})
    assert second["member_id"] == first["member_id"]
    assert second["member_token"] != first["member_token"]
    with pytest.raises(RoomError) as exc:
        store.state(first["member_token"])
    assert exc.value.code == "invalid_token"


def test_token_rejoin_preserves_member_and_token(tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    host = store.create({"name": "客厅"})
    guest = store.join({"room_code": host["room_code"], "member_name": "手机", "device_id": "d_guest"})
    returned = store.join({"room_code": host["room_code"], "member_name": "手机回来",
                           "device_id": "other-device", "member_token": guest["member_token"]})
    assert returned["member_id"] == guest["member_id"]
    assert returned["member_token"] == guest["member_token"]
    assert store.count(host["room_code"]) == 2


def test_rejoin_does_not_consume_room_capacity(tmp_path):
    store = RoomStore(tmp_path / "rooms.json")
    host = store.create({"name": "满员测试", "max_members": 2})
    first = store.join({"room_code": host["room_code"], "member_name": "设备", "device_id": "d1"})
    repeated = store.join({"room_code": host["room_code"], "member_name": "设备重连", "device_id": "d1"})
    assert repeated["member_id"] == first["member_id"]
    assert store.count(host["room_code"]) == 2
    with pytest.raises(RoomError) as exc:
        store.join({"room_code": host["room_code"], "member_name": "新设备", "device_id": "d2"})
    assert exc.value.code == "room_full"
