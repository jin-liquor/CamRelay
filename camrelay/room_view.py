"""聊天室 MVP 房间页：成员名册、有限路数宫格和独立播放器。"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import (
    QCheckBox, QGridLayout, QHBoxLayout, QLabel, QLineEdit, QListWidget,
    QListWidgetItem, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from .credentials import camcode_to_path, save_config
from .ffmpeg_util import ffmpeg
from .player import Player
from .room_client import RoomAPIError, RoomClient
from .video_widget import VideoWidget
from .widgets import Card
from . import theme


MAX_DECODE_PLAYERS = 4


class RoomStreamRecorder:
    """把聊天室收到的单路音画流原样保存为 TS。"""

    def __init__(self, url: str, output: Path):
        self.url = url
        self.output = output
        self.process: subprocess.Popen | None = None
        self.state = "idle"
        self.error = ""
        self._stderr_thread: threading.Thread | None = None

    @property
    def size_bytes(self) -> int:
        try:
            return self.output.stat().st_size
        except OSError:
            return 0

    def start(self) -> bool:
        if self.process is not None and self.process.poll() is None:
            return True
        self.state = "starting"
        self.error = ""
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        try:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            self.process = subprocess.Popen(
                [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
                 "-i", self.url, "-map", "0:v?", "-map", "0:a?", "-c", "copy",
                 "-f", "mpegts", str(self.output)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE, creationflags=creation,
            )
        except OSError as exc:
            self.process = None
            self.state = "error"
            self.error = str(exc)
            return False
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, daemon=True, name="RoomRecordStderr")
        self._stderr_thread.start()
        self.state = "recording"
        return True

    def _drain_stderr(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        for raw in iter(process.stderr.readline, b""):
            text = raw.decode("utf-8", "replace").strip()
            if text:
                self.error = text

    def refresh(self) -> str:
        process = self.process
        if process is not None and process.poll() is not None:
            if process.returncode == 0:
                self.state = "stopped"
            else:
                self.state = "error"
                if not self.error:
                    self.error = f"ffmpeg 退出码 {process.returncode}"
        return self.state

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is None:
            return
        try:
            if process.stdin and process.poll() is None:
                process.stdin.write(b"q\n")
                process.stdin.flush()
        except (BrokenPipeError, OSError):
            pass
        try:
            process.wait(timeout=4)
        except subprocess.TimeoutExpired:
            process.kill()
            try:
                process.wait(timeout=2)
            except OSError:
                pass
        self.state = "stopped" if process.returncode == 0 else "error"
        if self.state == "error" and not self.error:
            self.error = f"ffmpeg 退出码 {process.returncode}"


class RoomTile(QWidget):
    clicked = pyqtSignal(str)
    mute_toggled = pyqtSignal(str, bool)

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
        # 用文字而不是 emoji：🔊 在部分 Windows 字体下会渲染成空方块。
        # 宽度给够，否则"有声"两个字会挤在一起看不出是什么。
        self.btn_fullscreen = QPushButton("全屏")
        self.btn_fullscreen.setObjectName("compact")
        self.btn_fullscreen.setFixedHeight(26)
        self.btn_fullscreen.setToolTip("全屏显示该成员视频，按 Esc 退出")
        self.btn_fullscreen.clicked.connect(self.video.show_fullscreen)
        self.btn_mute = QPushButton("有声")
        self.btn_mute.setCheckable(True)
        self.btn_mute.setFixedSize(52, 26)
        self.btn_mute.setCursor(Qt.PointingHandCursor)
        self.btn_mute.setToolTip("点一下静音这一路，再点恢复")
        self.btn_mute.setFocusPolicy(Qt.NoFocus)
        # 关键：不让点击冒泡到 RoomTile，否则点静音会顺带切换"放大这一路"。
        self.btn_mute.setAttribute(Qt.WA_NoMousePropagation, True)
        self.btn_mute.toggled.connect(
            lambda checked: self.mute_toggled.emit(self.member_id, checked))
        head = QHBoxLayout()
        head.setContentsMargins(6, 4, 6, 4)
        head.addWidget(self.title, 1)
        head.addWidget(self.btn_fullscreen)
        head.addWidget(self.btn_mute)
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

    def set_muted(self, muted: bool):
        self.btn_mute.blockSignals(True)
        self.btn_mute.setChecked(muted)
        self.btn_mute.setText("静音" if muted else "有声")
        self.btn_mute.setToolTip("已静音，点一下恢复" if muted else "点一下静音这一路")
        self.btn_mute.blockSignals(False)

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
    player_stats = pyqtSignal(int, str, object)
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
        self._player_specs: dict[str, tuple[str, int, int, bool]] = {}
        self._player_token_seq = 0
        self._muted_members: set[str] = set()
        # 已判定连不上的成员 -> 当时用的 spec。spec 变了（对方开推了）才重试，
        # 否则每轮心跳都重建播放器，就成了满屏 404 刷日志。
        self._player_failed: dict[str, tuple[str, int, int]] = {}
        self._last_player_sync_key = None
        self._room_recorders: dict[str, RoomStreamRecorder] = {}
        self._room_record_specs: dict[str, str] = {}
        self._room_record_paths: dict[str, Path] = {}
        self._selected = ""
        self._self_member_id = ""
        self._default_room = False
        self._stream_touched = False
        # 推流由用户在聊天室里主动开启；进入页面默认不推。
        self._pushing = False
        extra = self.app.cfg.extra
        self._device_id = extra.get("room_device_id", "")
        if not self._device_id:
            self._device_id = "d_" + uuid.uuid4().hex
            extra["room_device_id"] = self._device_id
            try:
                save_config(self.app.cfg)
            except Exception:
                pass
        self._member_name = str(extra.get("room_member_name", "")).strip()
        if not self._member_name or len(self._member_name) != 6 or not self._member_name.isdigit():
            import secrets
            self._member_name = "".join(secrets.choice("0123456789") for _ in range(6))
            extra["room_member_name"] = self._member_name
            try:
                save_config(self.app.cfg)
            except Exception:
                pass
        self._operation_lock = threading.Lock()
        self._heartbeat_timer = QTimer(self)
        self._heartbeat_timer.setInterval(20_000)
        self._heartbeat_timer.timeout.connect(self._heartbeat)
        self._record_status_timer = QTimer(self)
        self._record_status_timer.setInterval(2_000)
        self._record_status_timer.timeout.connect(self._update_room_record_status)
        self._build()
        self.result.connect(self._on_result)
        self.frame.connect(self._on_frame)
        self.player_state.connect(self._on_player_state)
        self.player_stats.connect(self._on_player_stats)
        self.player_log.connect(self._on_player_log)

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 14)
        outer.setSpacing(12)

        form = Card("聊天室")
        row1 = QHBoxLayout()
        self.ed_member_name = QLineEdit(self._member_name)
        self.ed_member_name.setPlaceholderText("成员名")
        self.ed_member_name.setMaxLength(24)
        self.btn_member_name = QPushButton("换一个")
        self.btn_member_name.setFixedWidth(72)
        self.btn_member_name.clicked.connect(self.regenerate_member_name)
        self.ed_stream = QLineEdit()
        self.ed_stream.setPlaceholderText("我的流标识")
        self.ed_stream.setToolTip("留空则其他人看不到你的画面")
        self.ed_stream.textEdited.connect(self._stream_edited)
        self.lb_stream_hint = QLabel("自动填好，一般不用改；留空则其他人看不到你的画面")
        self.lb_stream_hint.setObjectName("subtle")
        self.lb_stream_hint.setWordWrap(True)
        row1.addWidget(QLabel("成员名"))
        row1.addWidget(self.ed_member_name, 1)
        row1.addWidget(self.btn_member_name)
        form.body.addLayout(row1)
        form.body.addWidget(QLabel("我的流标识（自动填好，一般不用改）"))
        form.body.addWidget(self.ed_stream)
        form.body.addWidget(self.lb_stream_hint)
        row2 = QHBoxLayout()
        self.ed_code = QLineEdit()
        self.ed_code.setPlaceholderText("输入别人的 6 位房间码")
        self.ed_code.setMaxLength(6)
        self.ed_code.setFont(QFont("Consolas", 11))
        self.btn_join = QPushButton("确认并加入")
        self.btn_join.setObjectName("primary")
        self.btn_join.clicked.connect(self.join_room)
        row2.addWidget(QLabel("加入房间"))
        row2.addWidget(self.ed_code, 1)
        row2.addWidget(self.btn_join)
        form.body.addLayout(row2)
        record_row = QHBoxLayout()
        self.chk_room_record = QCheckBox("录制聊天室音画")
        self.chk_room_record.setChecked(True)
        self.chk_room_record.setToolTip("进入房间后，把每一路收到的画面和声音保存为本机 TS")
        self.chk_room_record.toggled.connect(self._sync_room_recording)
        self.lb_record = QLabel("未加入房间")
        self.lb_record.setObjectName("subtle")
        self.lb_record.setWordWrap(True)
        record_row.addWidget(self.chk_room_record)
        record_row.addWidget(self.lb_record, 1)
        form.body.addLayout(record_row)
        form.setVisible(False)

        info = Card()
        identity_row = QHBoxLayout()
        self.lb_room = QLabel("尚未加入房间")
        self.lb_room.setObjectName("bigState")
        self.lb_code = QLabel("")
        self.lb_code.setFont(QFont("Consolas", 18, QFont.Bold))
        self.lb_code.setStyleSheet(f"color:{theme.color('accent.fg')}")
        self.btn_copy = QPushButton("复制房间码")
        self.btn_copy.setObjectName("compact")
        self.btn_copy.clicked.connect(self.copy_code)
        self.btn_refresh_code = QPushButton("刷新房间码")
        self.btn_refresh_code.setObjectName("compact")
        self.btn_refresh_code.clicked.connect(self.refresh_default_room)
        self.btn_leave = QPushButton("退出房间")
        self.btn_leave.setObjectName("danger")
        self.btn_leave.clicked.connect(self.leave_room)
        self.btn_leave.setEnabled(False)
        self.btn_refresh_code.setEnabled(False)
        identity_row.addWidget(self.lb_room)
        identity_row.addWidget(self.lb_code)
        identity_row.addStretch(1)
        identity_row.addWidget(self.btn_copy)
        identity_row.addWidget(self.btn_refresh_code)
        identity_row.addWidget(self.btn_leave)
        info.body.addLayout(identity_row)

        action_row = QHBoxLayout()
        self.chk_mute = QCheckBox("全局静音")
        self.chk_mute.setToolTip("关闭所有聊天室声音")
        self.chk_mute.toggled.connect(self._sync_players)
        self.chk_room_push = QCheckBox("开启推流")
        self.chk_room_push.setToolTip(
            "进入聊天室默认不推流。勾选后开始把摄像头推到云端，"
            "房间里的其他成员才能看到你。切走页面会自动停止推流。")
        self.chk_room_push.toggled.connect(self._sync_room_push)
        self.lb_push = QLabel("未推流")
        self.lb_push.setObjectName("subtle")
        self.btn_side_toggle = QPushButton("成员")
        self.btn_side_toggle.setObjectName("compact")
        self.btn_side_toggle.setCheckable(True)
        self.btn_side_toggle.setChecked(True)
        self.btn_side_toggle.setToolTip("显示 / 隐藏右侧成员列表，把空间让给画面")
        self.btn_side_toggle.toggled.connect(self._toggle_side)
        self.btn_settings = QPushButton("设置")
        self.btn_settings.setObjectName("compact")
        self.btn_settings.setCheckable(True)
        self.btn_settings.setToolTip("展开或收起成员名、流标识、加入房间和录制设置")
        self.btn_settings.toggled.connect(form.setVisible)
        self.btn_settings.toggled.connect(
            lambda checked: self.btn_settings.setText("收起设置" if checked else "设置"))
        action_row.addWidget(self.chk_room_push)
        action_row.addWidget(self.lb_push)
        action_row.addSpacing(12)
        action_row.addWidget(self.chk_mute)
        action_row.addStretch(1)
        action_row.addWidget(self.btn_side_toggle)
        action_row.addWidget(self.btn_settings)
        info.body.addLayout(action_row)
        self.lb_notice = QLabel("")
        self.lb_notice.setObjectName("subtle")
        self.lb_notice.setWordWrap(True)
        info.body.addWidget(self.lb_notice)
        outer.addWidget(info)
        outer.addWidget(form)

        body = QHBoxLayout()
        body.setSpacing(8)
        self.grid = QGridLayout()
        self.grid.setSpacing(8)
        grid_host = QWidget()
        grid_host.setLayout(self.grid)
        grid_host.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        body.addWidget(grid_host, 1)

        # 成员列表可折叠：收起时整块隐藏，把宽度全给画面。
        # 开关按钮放在顶部工具栏（btn_side_toggle），不在卡片里留竖条。
        self.side_card = Card("成员列表")
        self.side_card.setMinimumWidth(200)
        self.side_card.setMaximumWidth(260)
        self.member_list = QListWidget()
        self.member_list.setAlternatingRowColors(True)
        self.side_card.body.addWidget(self.member_list)
        body.addWidget(self.side_card)
        outer.addLayout(body, 1)

    def _toggle_side(self, visible: bool = True):
        """显示/隐藏成员列表。收起时整块隐藏，横向空间全部让给画面。"""
        self._side_collapsed = not visible
        self.side_card.setVisible(visible)
        self.btn_side_toggle.setText("成员" if visible else "成员 ▸")
        self.btn_side_toggle.setToolTip(
            "隐藏右侧成员列表，把空间让给画面" if visible
            else "显示右侧成员列表")

    def showEvent(self, event):
        super().showEvent(event)
        self._update_stream_from_camcode()
        # 画面优先：第一次进聊天室就把成员列表和日志都收起来，
        # 需要时各点各的开关。
        if not getattr(self, "_initial_layout_done", False):
            self._initial_layout_done = True
            if not getattr(self, "_side_collapsed", False):
                self.btn_side_toggle.blockSignals(True)
                self.btn_side_toggle.setChecked(False)
                self.btn_side_toggle.blockSignals(False)
                self._toggle_side(False)
        console = getattr(self.app, "console", None)
        if console is not None and not getattr(console, "_folded", True):
            try:
                console.toggle_fold()
            except Exception:
                pass
        if self._client is None:
            QTimer.singleShot(0, self.ensure_default_room)
        else:
            # 从别的页面切回来：房间没退，只需把播放器重新拉起来
            QTimer.singleShot(0, self.resume)

    def _base_url(self) -> str:
        cred = self.app.cfg.cred()
        return cred.control_base() if cred else ""

    def _new_client(self) -> RoomClient:
        base = self._base_url()
        if not base:
            raise RoomAPIError("invalid_request", "请先在顶部配置服务器密钥")
        return RoomClient(base, timeout=8, retries=1)

    def _save_extra(self, key: str, value: str) -> None:
        self.app.cfg.extra[key] = value
        try:
            save_config(self.app.cfg)
        except Exception:
            pass

    def _update_stream_from_camcode(self) -> None:
        if self._stream_touched:
            return
        code = ""
        try:
            code = self.app.send_page.ed_cam.text().strip()
        except Exception:
            code = self.app.cfg.camcode.strip()
        try:
            path = camcode_to_path(code) if code else ""
        except ValueError:
            path = ""
        if self.ed_stream.text() != path:
            self.ed_stream.setText(path)

    def _stream_edited(self, _text: str) -> None:
        self._stream_touched = True

    def regenerate_member_name(self) -> None:
        import secrets
        self._member_name = "".join(secrets.choice("0123456789") for _ in range(6))
        self.ed_member_name.setText(self._member_name)
        self._save_extra("room_member_name", self._member_name)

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

    def _room_member_args(self) -> tuple[str, str]:
        member = self.ed_member_name.text().strip() or self._member_name
        self._member_name = member
        self._save_extra("room_member_name", member)
        return member, self.ed_stream.text().strip()

    def ensure_default_room(self):
        if self._client is not None:
            return
        self._update_stream_from_camcode()
        member, stream = self._room_member_args()
        self._begin_request("正在准备我的默认房间…")
        def request():
            client = self._new_client()
            token = str(self.app.cfg.extra.get("room_default_token", ""))
            if token:
                client.member_token = token
                try:
                    return client, client.state()
                except RoomAPIError as exc:
                    if exc.code not in ("invalid_token", "room_not_found"):
                        raise
                    client.clear_token()
            value = client.create("我的默认房间", member, stream, 4)
            self._save_extra("room_default_token", client.member_token)
            self._save_extra("room_default_code", str(value.get("room_code", "")))
            return client, value
        self._start_request("default", request)

    def join_room(self):
        code = self.ed_code.text().strip().upper()
        if len(code) != 6:
            self._notice("请输入 6 位房间码")
            return
        member, stream = self._room_member_args()
        self._begin_request("正在确认房间…")
        old_client = self._client
        def request():
            if old_client and old_client.member_token:
                try:
                    old_client.leave()
                except Exception:
                    pass
            client = self._new_client()
            client.by_code(code)
            value = client.join(code, member, stream, device_id=self._device_id,
                                member_token=None)
            return client, value
        self._start_request("join", request)

    def refresh_default_room(self):
        if not self._default_room:
            self._notice("当前不是我的默认房间，不能刷新房间码")
            return
        member, stream = self._room_member_args()
        self._begin_request("正在刷新房间码…")
        old_client = self._client
        def request():
            if old_client and old_client.member_token:
                try:
                    old_client.leave()
                except Exception:
                    pass
            client = self._new_client()
            value = client.create("我的默认房间", member, stream, 4)
            self._save_extra("room_default_token", client.member_token)
            self._save_extra("room_default_code", str(value.get("room_code", "")))
            return client, value
        self._start_request("refresh", request)

    def _begin_request(self, text: str):
        self._generation += 1
        self.btn_join.setEnabled(False)
        self.btn_refresh_code.setEnabled(False)
        self._notice(text)

    def _on_result(self, generation: int, action: str, value):
        if generation != self._generation:
            return
        self.btn_join.setEnabled(True)
        self.btn_refresh_code.setEnabled(bool(self._client and self._default_room))
        if isinstance(value, Exception):
            self._notice(self._error_text(value))
            if action == "leave":
                self.btn_leave.setEnabled(True)
            if action in ("leave", "heartbeat") and getattr(value, "code", "") in ("invalid_token", "room_not_found"):
                self._clear_room("房间已结束或身份失效，请重新加入")
            return
        if action in ("create", "join", "default", "refresh"):
            self._client, value = value
            self._default_room = action in ("default", "refresh")
            self._room_data = value
            self.lb_room.setText(f"房间：{value.get('room', {}).get('name', '')}")
            self.lb_code.setText(value.get("room_code") or
                                 value.get("room", {}).get("room_code", "") or
                                 self.ed_code.text().upper())
            self.btn_leave.setEnabled(True)
            self._self_member_id = value.get("self_member_id") or value.get("member_id", "")
            self._notice("已加入房间，正在加载成员")
            self._heartbeat_timer.start()
            if "members" in value:
                self._apply_members(value.get("members", []))
                self._notice(f"在线成员 {len(self._members)} 人")
            else:
                self._start_request("state", self._client.state)
        elif action in ("state", "heartbeat"):
            if action == "state":
                self._room_data = value.get("room", self._room_data)
                self._self_member_id = value.get("self_member_id", self._self_member_id)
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
        signature = tuple(sorted((
            str(m.get("member_id", "")), str(m.get("name", "未命名")),
            bool(m.get("online", False)), bool(m.get("streaming", False)),
            str(m.get("read_url", "")),
        ) for m in members))
        changed = signature != getattr(self, "_members_signature", None)
        if not changed:
            return
        self._members_signature = signature
        previous = {m.get("member_id", "") for m in self._members}
        self._members = list(members)
        current = {m.get("member_id", "") for m in self._members}
        for member_id in previous - current:
            player = self._players.pop(member_id, None)
            self._player_tokens.pop(member_id, None)
            self._player_specs.pop(member_id, None)
            if player:
                threading.Thread(target=self._stop_player, args=(player,), daemon=True).start()
            if self._selected == member_id:
                self._selected = ""
                self._notice("有成员已离开房间")
        self.member_list.setUpdatesEnabled(False)
        try:
            self.member_list.clear()
            for member in self._members:
                status = "在线" if member.get("online", False) else "离线"
                streaming = " · 推流中" if member.get("streaming") else " · 未推流"
                item = QListWidgetItem(f"{member.get('name', '未命名')}  [{status}{streaming}]")
                item.setData(Qt.UserRole, member.get("member_id", ""))
                self.member_list.addItem(item)
        finally:
            self.member_list.setUpdatesEnabled(True)
        self._rebuild_grid()
        self._sync_players()
        self._sync_room_recording(self.chk_room_record.isChecked())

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
            tile.mute_toggled.connect(self._set_member_muted)
            tile.set_muted(member_id in self._muted_members)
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

    def _set_member_muted(self, member_id: str, muted: bool):
        if muted:
            self._muted_members.add(member_id)
        else:
            self._muted_members.discard(member_id)
        tile = self._tiles.get(member_id)
        if tile:
            tile.set_muted(muted)
        self._sync_players()

    def _sync_players(self):
        # 只订阅「真的在推流」的成员。服务端已经用 MediaMTX 管理 API 判过
        # 每路是否 online，没在推流的人 read_url 是空的 —— 以前拿到的地址
        # 一样但没人推，Player 就会一直重连、把日志刷满。
        streams = {m.get("member_id", ""): m for m in self._members
                   if m.get("member_id") and m.get("read_url")
                   and m.get("streaming", True)}
        wanted = []
        if self._selected in streams:
            wanted.append(self._selected)
        for member in self._members:
            mid = member.get("member_id", "")
            if mid in streams and mid not in wanted and len(wanted) < MAX_DECODE_PLAYERS:
                wanted.append(mid)

        # 按并发路数分配解码线程：宫格里同时解 N 路软解时，如果每路都让
        # ffmpeg 开满全部核，会互相抢导致整体掉帧（换到核数少的机器上尤其明显）。
        # 这里按"每路分到总核数的 1/N，最少 1 个"来限流。
        import os as _os
        cpu_total = _os.cpu_count() or 4
        per_player_threads = max(1, min(4, cpu_total // max(1, len(wanted))))
        specs = {}
        for mid in wanted:
            if mid == self._selected:
                # 放大的那一路给高分辨率和原生帧率
                width, height, fps = 1280, 720, 0
            else:
                # 宫格里的次要画面：低分辨率 + 降帧。
                # 缩略图本来就看不清细节，480x270/15fps 已经够，
                # 而这两项能把缩放和色彩转换的开销砍掉一大半 ——
                # 那才是真正吃 CPU 的地方（解码本身只占小头）。
                width, height, fps = 480, 270, 15
            url = streams[mid].get("read_url", "")
            # 把"当前可用的硬解后端"也纳入 spec：后台探测完成后它会变化，
            # 下一轮同步就会自动用新参数重建这一路，用户不用手动重连。
            try:
                from .ffmpeg_util import cached_hwaccel
                hw = cached_hwaccel(url)
            except Exception:
                hw = ""
            specs[mid] = (url, width, height, fps, hw)
        replaced = {}
        for mid, player in list(self._players.items()):
            if mid not in specs or self._player_specs.get(mid) != specs[mid]:
                self._players.pop(mid, None)
                self._player_tokens.pop(mid, None)
                self._player_specs.pop(mid, None)
                if mid in specs:
                    replaced[mid] = player
                else:
                    threading.Thread(target=self._stop_player, args=(player,), daemon=True).start()
        for member in self._members:
            mid = member.get("member_id", "")
            tile = self._tiles.get(mid)
            if tile is None:
                continue
            if mid == self._self_member_id:
                if mid not in streams:
                    tile.clear("本机流未推送")
                    continue
            elif mid not in streams:
                tile.clear("未推流")
                continue
            if mid not in wanted:
                tile.clear("未订阅（最多 4 路）")
                continue
            if mid in self._players:
                self._players[mid].set_audio_enabled(
                    not self.chk_mute.isChecked() and mid not in self._muted_members)
                continue
            url, width, height, fps, _hw = specs[mid]
            tile.set_status("连接中…")
            self._player_token_seq += 1
            token = self._player_token_seq
            self._player_tokens[mid] = token
            player = Player(
                on_frame=lambda arr, w, h, t=token, m=mid: self.frame.emit(t, m, arr, w, h),
                on_state=lambda st, msg, t=token, m=mid: self.player_state.emit(t, m, st, msg),
                on_stats=lambda s, t=token, m=mid: self.player_stats.emit(t, m, s),
                on_log=lambda text, m=mid: self.player_log.emit(f"{m}: {text}"),
                max_width=width, max_height=height, audio=True, jitter=True,
                decode_threads=per_player_threads, hwdecode=True, max_fps=fps,
            )
            player.set_audio_enabled(
                not self.chk_mute.isChecked() and mid not in self._muted_members)
            self._players[mid] = player
            self._player_specs[mid] = specs[mid]
            threading.Thread(target=self._replace_player,
                             args=(mid, replaced.get(mid), player, url, token),
                             daemon=True, name=f"RoomPlayer-{mid}").start()

    def _sync_room_recording(self, checked: bool):
        """Keep one recorder per remote published stream while recording is enabled."""
        if not checked or self._client is None:
            self._stop_room_recorders()
            self._update_room_record_status()
            return

        wanted = {
            str(member.get("member_id")): str(member.get("read_url"))
            for member in self._members
            if member.get("member_id") and member.get("read_url")
            and member.get("member_id") != self._self_member_id
            and member.get("online", True)
        }
        for member_id, recorder in list(self._room_recorders.items()):
            if wanted.get(member_id) != self._room_record_specs.get(member_id):
                recorder.stop()
                self._room_recorders.pop(member_id, None)
                self._room_record_specs.pop(member_id, None)
        for member in self._members:
            member_id = str(member.get("member_id", ""))
            url = wanted.get(member_id)
            if not url or member_id in self._room_recorders:
                continue
            room_code = re.sub(r"[^A-Za-z0-9_-]", "", self.lb_code.text().strip()) or "room"
            member_name = re.sub(r"[^\w-]", "_",
                                 str(member.get("name", member_id)), flags=re.UNICODE).strip("_") or member_id
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
            output_dir = Path(self.app.cfg.record_dir or
                              (Path.home() / "CamRelay" / "recordings"))
            output = output_dir / "rooms" / f"{room_code}_{member_name}_{stamp}.ts"
            recorder = RoomStreamRecorder(url, output)
            self._room_recorders[member_id] = recorder
            self._room_record_specs[member_id] = url
            if not recorder.start():
                self._notice(f"成员 {member_name} 的房间录制启动失败：{recorder.error}")
        if self._room_recorders and not self._record_status_timer.isActive():
            self._record_status_timer.start()
        self._update_room_record_status()

    def _stop_room_recorders(self):
        self._record_status_timer.stop()
        recorders, self._room_recorders = self._room_recorders, {}
        self._room_record_specs.clear()
        for recorder in recorders.values():
            recorder.stop()

    def _update_room_record_status(self):
        active = []
        failed = []
        ended = []
        total_bytes = 0
        for member_id, recorder in list(self._room_recorders.items()):
            state = recorder.refresh()
            total_bytes += recorder.size_bytes
            member = next((m for m in self._members
                           if str(m.get("member_id")) == member_id), {})
            name = str(member.get("name", member_id))
            if state == "recording":
                active.append(name)
            elif state == "error":
                failed.append(f"{name}: {recorder.error or 'ffmpeg异常退出'}")
            elif state == "stopped":
                ended.append(name)
        size_mb = total_bytes / (1024 * 1024)
        if active:
            status = f"录制 {', '.join(active)} · {size_mb:.1f} MB"
        elif failed:
            status = f"录制失败：{'; '.join(failed)} · {size_mb:.1f} MB"
        elif ended:
            status = f"录制已结束：{', '.join(ended)} · {size_mb:.1f} MB"
        elif self._client:
            status = "等待远端成员推流" if self.chk_room_record.isChecked() else "录制已关闭"
        else:
            status = "未加入房间"
        self.lb_record.setText(status)

    def _replace_player(self, member_id: str, old_player: Player | None,
                        player: Player, url: str, token: int):
        if old_player:
            self._stop_player(old_player)
        if self._player_tokens.get(member_id) != token:
            self._stop_player(player)
            return
        self._start_player(member_id, player, url)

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
            # 对方没在推流时不要反复重连刷日志：标记这一路已放弃，
            # 等成员列表里 read_url 变了（对方真的开始推流）再重启。
            self._player_failed[member_id] = self._player_specs.get(member_id)
            self._notice(f"成员 {tile.name} 的视频连接失败（对方可能没在推流）")

    def _on_player_stats(self, token: int, member_id: str, stats):
        """把实时帧率和丢帧显示在格子上，用户一眼看出是哪一路在卡。"""
        if token != self._player_tokens.get(member_id):
            return
        tile = self._tiles.get(member_id)
        if not tile:
            return
        fps = getattr(stats, "fps", 0.0)
        dropped = getattr(stats, "dropped", 0)
        if dropped > 0:
            tile.set_status(f"{fps:.0f} fps · 丢 {dropped} 帧", fps >= 20)
        else:
            tile.set_status(f"{fps:.0f} fps", fps >= 20)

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
        self._stop_room_recorders()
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
        self._stop_room_recorders()
        self._stop_players()
        if self._client:
            self._client.clear_token()
        self._client = None
        self._members = []
        self._room_data = {}
        self._selected = ""
        self._self_member_id = ""
        self._apply_members([])
        self.lb_room.setText("尚未加入房间")
        self.lb_code.clear()
        self.btn_leave.setEnabled(False)
        self._notice(notice)

    def suspend(self):
        """切到别的页面时调用：停播放器 + 停推流，保留房间身份和心跳。

        切页不是退房。这里停掉全部 ffmpeg 播放进程和本机推流省资源，但
        member_token、房间码、心跳都留着，切回来直接重新订阅，
        不用重新 join 一次（那才是切页卡顿的原因）。
        """
        self._stop_players()
        if self._pushing:
            self._stop_push("切走页面，已自动停止推流")

    def resume(self):
        """切回聊天室页时调用：把播放器重新拉起来。

        推流不自动恢复 —— 用户进来时没主动开，切回来也不该替他开。
        """
        self._sync_players()

    def _sync_room_push(self, checked: bool):
        """用户勾选/取消「开启推流」。"""
        if checked:
            self._start_push()
        else:
            self._stop_push("已停止推流")

    def _start_push(self):
        send_page = getattr(self.app, "send_page", None)
        if send_page is None:
            self._push_failed("找不到录制页，无法推流")
            return
        if send_page.recorder is not None:
            # 已经在推了（比如用户在录制页手动开的），直接认这个状态
            self._pushing = True
            self.lb_push.setText("推流中")
            self._notice("检测到已在推流，沿用当前推流")
            return
        self._notice("正在启动推流…")
        try:
            send_page.start(auto=True, force_push=True)
        except Exception as exc:  # noqa: BLE001
            self._push_failed(f"启动推流失败：{exc}")
            return
        if send_page.recorder is None:
            # start() 里因为 CamCode/ServerKey 之类被挡下了
            self._push_failed("推流未启动，请检查录制页的摄像头和服务器密钥")
            return
        self._pushing = True
        self.lb_push.setText("推流中")
        self._notice("推流已启动，房间里的成员可以看到你")

    def _stop_push(self, notice: str):
        self._pushing = False
        self.lb_push.setText("未推流")
        send_page = getattr(self.app, "send_page", None)
        if send_page is not None and send_page.recorder is not None:
            try:
                send_page.stop()
            except Exception as exc:  # noqa: BLE001
                self._notice(f"停止推流出错：{exc}")
                return
        if notice:
            self._notice(notice)

    def _push_failed(self, message: str):
        self._pushing = False
        self.lb_push.setText("未推流")
        self.chk_room_push.blockSignals(True)
        self.chk_room_push.setChecked(False)
        self.chk_room_push.blockSignals(False)
        self._notice(message)

    def stop(self):
        """主窗口关闭时调用；不等待网络和 ffmpeg 回收。"""
        self._generation += 1
        self._heartbeat_timer.stop()
        if self._pushing:
            self._stop_push("")
        self._stop_room_recorders()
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
