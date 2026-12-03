"""聊天室 MVP 房间页：成员名册、有限路数宫格和独立播放器。"""
from __future__ import annotations

import threading
import uuid
from typing import Any

import numpy as np
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSpinBox, QVBoxLayout, QWidget,
)

from .player import Player
from .room_client import RoomAPIError, RoomClient
from .video_widget import VideoWidget
from .widgets import Card
from . import theme


MAX_DECODE_PLAYERS = 4


class RoomTile(QWidget):
    clicked = pyqtSignal(str)

    def __init__(self, member_id: str, name: str, parent=None):
        super().__init__(parent)
        self.member_id = member_id
        self.name = name
        self.video = VideoWidget()
        self.video.setMinimumSize(180, 110)
        self.title = QLabel(name)
        self.title.setObjectName("cardTitle")
        self.status = QLabel("等待订阅")
        self.status.setObjectName("subtle")
        self.status.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        head = QHBoxLayout()
        head.setContentsMargins(6, 4, 6, 4)
        head.addWidget(self.title, 1)
        head.addWidget(self.status)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(1, 1, 1, 1)
        layout.setSpacing(0)
        layout.addLayout(head)
        layout.addWidget(self.video, 1)
        self.setStyleSheet(
            f"RoomTile {{ border: 1px solid {theme.color('border.default')}; "
            "border-radius: 6px; }")
        self.setCursor(Qt.PointingHandCursor)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.clicked.emit(self.member_id)
        super().mousePressEvent(event)

    def set_status(self, text: str, good: bool = False):
        self.status.setText(text)
        self.status.setStyleSheet(
            f"color:{theme.color('success.fg' if good else 'fg.muted')}")

    def clear(self, text: str):
        self.video.clear(text)
        self.set_status(text)


class RoomView(QWidget):
    """房间页；所有 RoomClient 方法都只在守护线程中调用。"""
    result = pyqtSignal(int, str, object)
    frame = pyqtSignal(int, str, object, int, int)
    player_state = pyqtSignal(int, str, str, str)
    player_log = pyqtSignal(str)

    def __init__(self, app):
        super().__init__()
        self.app = app
        self._generation = 0
        self._client: RoomClient | None = None
        self._room_data: dict[str, Any] = {}
        self._members: list[dict[str, Any]] = []
        self._tiles: dict[str, RoomTile] = {}
        self._players: dict[str, Player] = {}
        self._player_tokens: dict[str, int] = {}
        self._player_specs: dict[str, tuple[str, int, int]] = {}
        self._player_token_seq = 0
        self._selected = ""
        self._device_id = self.app.cfg.extra.get("room_device_id", "")
        if not self._device_id:
            self._device_id = "d_" + uuid.uuid4().hex
            self.app.cfg.extra["room_device_id"] = self._device_id
            try:
                from .credentials import save_config
                save_config(self.app.cfg)
            except Exception:
                pass
        self._operation_lock = threading.Lock()
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.setInterval(20_000)
        self._heartbeat_timer.timeout.connect(self._heartbeat)
        self._build()
        self.result.connect(self._on_result)
        self.frame.connect(self._on_frame)
        self.player_state.connect(self._on_player_state)
        self.player_log.connect(self._on_player_log)

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 14)
        outer.setSpacing(12)

        form = Card("创建或加入房间")
        row1 = QHBoxLayout()
        self.ed_room_name = QLineEdit()
        self.ed_room_name.setPlaceholderText("房间名，例如：客厅")
        self.ed_member_name = QLineEdit()
        self.ed_member_name.setPlaceholderText("成员名")
        self.ed_stream = QLineEdit()
        self.ed_stream.setPlaceholderText("自己的推流 path（可空）")
        row1.addWidget(self.ed_room_name, 2)
        row1.addWidget(self.ed_member_name, 2)
        row1.addWidget(self.ed_stream, 3)
        form.body.addLayout(row1)
        row2 = QHBoxLayout()
        self.sp_max = QSpinBox()
        self.sp_max.setRange(2, 8)
        self.sp_max.setValue(4)
        self.sp_max.setPrefix("人数上限 ")
        self.ed_code = QLineEdit()
        self.ed_code.setPlaceholderText("加入时输入 6 位房间码")
        self.ed_code.setMaxLength(6)
        self.ed_code.setFont(QFont("Consolas", 11))
        self.btn_create = QPushButton("创建房间")
        self.btn_create.setObjectName("primary")
        self.btn_join = QPushButton("确认并加入")
        self.btn_create.clicked.connect(self.create_room)
        self.btn_join.clicked.connect(self.join_room)
        row2.addWidget(self.sp_max)
        row2.addWidget(self.ed_code, 1)
        row2.addWidget(self.btn_create)
        row2.addWidget(self.btn_join)
        form.body.addLayout(row2)
        outer.addWidget(form)

        info = Card()
        info_row = QHBoxLayout()
        self.lb_room = QLabel("尚未加入房间")
        self.lb_room.setObjectName("bigState")
        self.lb_code = QLabel("")
        self.lb_code.setFont(QFont("Consolas", 18, QFont.Bold))
        self.lb_code.setStyleSheet(f"color:{theme.color('accent.fg')}")
        self.btn_copy = QPushButton("复制房间码")
        self.btn_copy.clicked.connect(self.copy_code)
        self.btn_leave = QPushButton("退出房间")
        self.btn_leave.clicked.connect(self.leave_room)
        self.btn_leave.setEnabled(False)
        self.lb_notice = QLabel("")
        self.lb_notice.setObjectName("subtle")
        info_row.addWidget(self.lb_room)
        info_row.addWidget(self.lb_code)
        info_row.addWidget(self.btn_copy)
        info_row.addWidget(self.btn_leave)
        info_row.addWidget(self.lb_notice, 1)
        info.body.addLayout(info_row)
        outer.addWidget(info)

        body = QHBoxLayout()
        self.grid = QGridLayout()
        self.grid.setSpacing(8)
        grid_host = QWidget()
        grid_host.setLayout(self.grid)
        body.addWidget(grid_host, 1)
        side = Card("成员列表")
        side.setFixedWidth(250)
        self.member_list = QListWidget()
        self.member_list.setAlternatingRowColors(True)
        side.body.addWidget(self.member_list)
        body.addWidget(side)
        outer.addLayout(body, 1)

    def _base_url(self) -> str:
        cred = self.app.cfg.cred()
        return cred.control_base() if cred else ""

    def _new_client(self) -> RoomClient:
        base = self._base_url()
        if not base:
            raise RoomAPIError("invalid_request", "请先在顶部配置服务器密钥")
        return RoomClient(base, timeout=8, retries=1)

    def _start_request(self, action: str, fn):
        generation = self._generation
        def run():
            try:
                with self._operation_lock:
                    value = fn()
                self.result.emit(generation, action, value)
            except Exception as exc:  # noqa: BLE001
                self.result.emit(generation, action, exc)
        threading.Thread(target=run, daemon=True, name=f"Room-{action}").start()

    def create_room(self):
        name = self.ed_room_name.text().strip()
        member = self.ed_member_name.text().strip() or "我的设备"
        stream = self.ed_stream.text().strip()
        if not name:
            self._notice("请填写房间名")
            return
        self._begin_request("正在创建房间…")
        def request():
            client = self._new_client()
            value = client.create(name, member, stream, self.sp_max.value())
            return client, value
        self._start_request("create", request)

    def join_room(self):
        code = self.ed_code.text().strip().upper()
        member = self.ed_member_name.text().strip() or "我的设备"
        stream = self.ed_stream.text().strip()
        if len(code) != 6:
            self._notice("请输入 6 位房间码")
            return
        self._begin_request("正在确认房间…")
        def request():
            client = self._new_client()
            client.by_code(code)
            value = client.join(code, member, stream, device_id=self._device_id,
                                member_token=None)
            return client, value
        self._start_request("join", request)

    def _begin_request(self, text: str):
        self._generation += 1
        self.btn_create.setEnabled(False)
        self.btn_join.setEnabled(False)
        self._notice(text)

    def _on_result(self, generation: int, action: str, value):
        if generation != self._generation:
            return
        self.btn_create.setEnabled(True)
        self.btn_join.setEnabled(True)
        if isinstance(value, Exception):
            self._notice(self._error_text(value))
            if action == "leave":
                self.btn_leave.setEnabled(True)
            if action in ("leave", "heartbeat") and getattr(value, "code", "") in ("invalid_token", "room_not_found"):
                self._clear_room("房间已结束或身份失效，请重新加入")
            return
        if action in ("create", "join"):
            self._client, value = value
            self._room_data = value
            self.lb_room.setText(f"房间：{value.get('room', {}).get('name', '')}")
            self.lb_code.setText(value.get("room_code", "") or self.ed_code.text().upper())
            self.btn_leave.setEnabled(True)
            self._notice("已加入房间，正在加载成员")
            self._heartbeat_timer.start()
            self._start_request("state", self._client.state)
        elif action in ("state", "heartbeat"):
            if action == "state":
                self._room_data = value.get("room", self._room_data)
            self._apply_members(value.get("members", []))
            self._notice(f"在线成员 {len(self._members)} 人")
        elif action == "leave":
            self._clear_room("已退出房间")

    @staticmethod
    def _error_text(exc: Exception) -> str:
        if isinstance(exc, RoomAPIError):
            return str(exc)
        return f"聊天室请求失败：{exc}"

    def _notice(self, text: str):
        self.lb_notice.setText(text)
        try:
            self.app.console.append("app", f"[room] {text}")
        except Exception:
            pass

    def _apply_members(self, members: list[dict[str, Any]]):
        previous = {m.get("member_id", "") for m in self._members}
        self._members = list(members)
        current = {m.get("member_id", "") for m in self._members}
        for member_id in previous - current:
            player = self._players.pop(member_id, None)
            self._player_tokens.pop(member_id, None)
            if player:
                threading.Thread(target=self._stop_player, args=(player,), daemon=True).start()
            if self._selected == member_id:
                self._selected = ""
                self._notice("有成员已离开房间")
        self.member_list.clear()
        for member in self._members:
            status = "在线" if member.get("online", False) else "离线"
            streaming = " · 推流中" if member.get("read_url") else " · 未推流"
            item = QListWidgetItem(f"{member.get('name', '未命名')}  [{status}{streaming}]")
            item.setData(Qt.UserRole, member.get("member_id", ""))
            self.member_list.addItem(item)
        if previous != current:
            self._rebuild_grid()
        else:
            for member in self._members:
                tile = self._tiles.get(member.get("member_id", ""))
                if tile:
                    tile.name = member.get("name", "未命名")
                    tile.title.setText(tile.name)
        self._sync_players()

    def _rebuild_grid(self):
        while self.grid.count():
            item = self.grid.takeAt(0)
            if item.widget():
                item.widget().deleteLater()
        self._tiles.clear()
        count = len(self._members)
        for index, member in enumerate(self._members):
            member_id = member.get("member_id", "")
            tile = RoomTile(member_id, member.get("name", "未命名"))
            tile.clicked.connect(self._select_tile)
            self._tiles[member_id] = tile
            if count <= 1:
                row, col = 0, 0
            elif count == 2:
                row, col = 0, index
            else:
                row, col = index // 2, index % 2
            self.grid.addWidget(tile, row, col)
        for row in range(2):
            self.grid.setRowStretch(row, 1)
        for col in range(2):
            self.grid.setColumnStretch(col, 1)

    def _select_tile(self, member_id: str):
        self._selected = "" if self._selected == member_id else member_id
        for mid, tile in self._tiles.items():
            tile.setStyleSheet(
                f"RoomTile {{ border: 2px solid {theme.color('accent.fg') if mid == self._selected else theme.color('border.default')}; border-radius: 6px; }}")
        self._sync_players()

    def _sync_players(self):
        streams = {m.get("member_id", ""): m for m in self._members
                   if m.get("member_id") and m.get("read_url")}
        wanted = []
        if self._selected in streams:
            wanted.append(self._selected)
        for member in self._members:
            mid = member.get("member_id", "")
            if mid in streams and mid not in wanted and len(wanted) < MAX_DECODE_PLAYERS:
                wanted.append(mid)

        specs = {}
        for mid in wanted:
            width, height = (1280, 720) if mid == self._selected else (640, 360)
            specs[mid] = (streams[mid].get("read_url", ""), width, height)
        for mid, player in list(self._players.items()):
            if mid not in specs or self._player_specs.get(mid) != specs[mid]:
                self._players.pop(mid, None)
                self._player_tokens.pop(mid, None)
                self._player_specs.pop(mid, None)
                threading.Thread(target=self._stop_player, args=(player,), daemon=True).start()
        for member in self._members:
            mid = member.get("member_id", "")
            tile = self._tiles.get(mid)
            if tile is None:
                continue
            if mid not in streams:
                tile.clear("未推流")
                continue
            if mid not in wanted:
                tile.clear("未订阅（最多 4 路）")
                continue
            if mid in self._players:
                continue
            url, width, height = specs[mid]
            tile.set_status("连接中…")
            self._player_token_seq += 1
            token = self._player_token_seq
            self._player_tokens[mid] = token
            player = Player(
                on_frame=lambda arr, w, h, t=token, m=mid: self.frame.emit(t, m, arr, w, h),
                on_state=lambda st, msg, t=token, m=mid: self.player_state.emit(t, m, st, msg),
                on_log=lambda text, m=mid: self.player_log.emit(f"{m}: {text}"),
                max_width=width, max_height=height, audio=False, jitter=True,
            )
            self._players[mid] = player
            self._player_specs[mid] = (url, width, height)
            threading.Thread(target=self._start_player, args=(mid, player, url),
                             daemon=True, name=f"RoomPlayer-{mid}").start()

    @staticmethod
    def _start_player(member_id: str, player: Player, url: str):
        try:
            player.start(url)
        except Exception:
            try:
                player.stop()
            except Exception:
                pass

    def _on_frame(self, token: int, member_id: str, arr: np.ndarray, w: int, h: int):
        if token != self._player_tokens.get(member_id):
            return
        tile = self._tiles.get(member_id)
        if tile:
            tile.video.set_frame(arr, w, h)

    def _on_player_state(self, token: int, member_id: str, state: str, message: str):
        if token != self._player_tokens.get(member_id):
            return
        tile = self._tiles.get(member_id)
        if not tile:
            return
        labels = {"connecting": "连接中…", "playing": "推流中", "stopped": "已停止",
                  "error": "连接失败", "idle": "未连接"}
        tile.set_status(labels.get(state, message or state), state == "playing")
        if state == "error":
            tile.video.clear("连接失败")
            self._notice(f"成员 {tile.name} 的视频连接失败")

    def _on_player_log(self, text: str):
        try:
            self.app.console.append("app", text)
        except Exception:
            pass

    def _heartbeat(self):
        if self._client and self._client.member_token:
            self._start_request("heartbeat", self._client.heartbeat)

    def copy_code(self):
        code = self.lb_code.text().strip()
        if code:
            self.window().windowHandle()
            from PyQt5.QtWidgets import QApplication
            QApplication.clipboard().setText(code)
            self._notice("房间码已复制")

    def leave_room(self):
        if not self._client:
            return
        self._generation += 1
        self._heartbeat_timer.stop()
        self.btn_leave.setEnabled(False)
        client = self._client
        self._start_request("leave", client.leave)
        self._stop_players()

    def _stop_players(self):
        players = list(self._players.values())
        self._players.clear()
        self._player_tokens.clear()
        self._player_specs.clear()
        for player in players:
            threading.Thread(target=self._stop_player, args=(player,), daemon=True).start()

    @staticmethod
    def _stop_player(player: Player):
        try:
            player.stop()
        except Exception:
            pass

    def _clear_room(self, notice: str):
        self._heartbeat_timer.stop()
        self._stop_players()
        if self._client:
            self._client.clear_token()
        self._client = None
        self._members = []
        self._room_data = {}
        self._selected = ""
        self._apply_members([])
        self.lb_room.setText("尚未加入房间")
        self.lb_code.clear()
        self.btn_leave.setEnabled(False)
        self._notice(notice)

    def stop(self):
        """主窗口关闭或切页时调用；不等待网络和 ffmpeg 回收。"""
        self._generation += 1
        self._heartbeat_timer.stop()
        self._stop_players()
        client = self._client
        self._client = None
        if client and client.member_token:
            threading.Thread(target=self._leave_quietly, args=(client,), daemon=True).start()
        self._players.clear()

    @staticmethod
    def _leave_quietly(client: RoomClient):
        try:
            client.leave()
        except Exception:
            pass

    def refresh_colors(self):
        self.lb_code.setStyleSheet(f"color:{theme.color('accent.fg')}")
