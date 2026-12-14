"""CamRelay 主窗口：发送端（录制+推流） / 接收端（观看+回放）双模式。"""
from __future__ import annotations

import html
import os
import re
import shutil
import threading
import time
from pathlib import Path

import numpy as np
from PyQt5.QtCore import (Qt, QEvent, QTimer, QThread, pyqtSignal,
                          QDateTime, QSize)
from PyQt5.QtGui import QFont, QIcon, QColor, QPalette
from PyQt5.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout, QGridLayout,
    QLabel, QLineEdit, QPushButton, QTextEdit, QFileDialog,
    QMessageBox, QGroupBox, QComboBox, QSpinBox, QCheckBox, QSplitter,
    QListWidget, QListWidgetItem, QFrame, QDialog, QDialogButtonBox, QScrollArea,
    QFormLayout, QProgressBar, QStackedWidget, QButtonGroup, QSizePolicy,
    QSystemTrayIcon, QMenu, QAction,
)

from . import APP_NAME, __version__, camwho, theme
from .credentials import (
    AppConfig, ServerCred, load_config, save_config,
    decode_server_key, encode_server_key, new_camcode,
    is_valid_camcode, normalize_camcode, camcode_to_path, config_dir,
)
from .recorder import Recorder, RecordOptions, probe_duration
from .player import Player, PlayerStats, build_stream_url
from .storage import Storage
from .video_widget import VideoWidget
from .widgets import Card, Console, NumericField
from .scheduler import Scheduler, load_schedule, save_schedule, ScheduleConfig
from .schedule_ui import SchedulePage
from .control import ControlClient, TriggerWatcher, ControlState
from .room_view import RoomView


# --------------------------------------------------------------------------- #
# 后台线程：把阻塞调用搬离 UI 线程
# --------------------------------------------------------------------------- #
class TaskThread(QThread):
    """跑一个函数，结果通过信号回主线程。"""

    done = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, fn, *args, **kwargs):
        super().__init__()
        self._fn, self._args, self._kwargs = fn, args, kwargs

    def run(self):
        try:
            self.done.emit(self._fn(*self._args, **self._kwargs))
        except Exception as exc:  # noqa: BLE001
            self.failed.emit(f"{type(exc).__name__}: {exc}")


class LocalCameraCapture:
    """从本机 DirectShow 摄像头采集 RGB 帧，不访问网络流或录像文件。"""

    def __init__(self, device: str, on_frame, on_error, width: int = 960,
                 height: int = 540, fps: int = 24):
        self.device = device
        self.on_frame = on_frame
        self.on_error = on_error
        self.width = width
        self.height = height
        self.out_w = width
        self.out_h = height
        self.fps = fps
        self.process = None
        self._thread = None
        self._stop = threading.Event()
        self._with_video_size = True
        self._stderr_buffer = bytearray()
        self._stderr_lock = threading.Lock()
        self._stderr_thread = None

    def _args(self, with_video_size: bool) -> list[str]:
        from .ffmpeg_util import ffmpeg

        # dshow 的设备名必须把引号保留在同一个参数里，否则带空格的设备名
        # 会被 ffmpeg 截断成第一个单词（例如 1080P USB Camera -> 1080P）。
        input_args = ["-rtbufsize", "64M"]
        if with_video_size:
            input_args.extend(["-video_size", "1280x720"])
        # dshow 的设备名在这里**不能加引号**：我们用列表方式传参，
        # subprocess 在 Windows 上已有自己的引号规则，再加一层引号会让
        # ffmpeg 把引号当成设备名的一部分，实测报
        #   Could not find video device with name ["1080P USB Camera"]
        # 带空格的设备名直接用 `video=名字 带空格` 即可，ffmpeg 会整体取走。
        #
        # 帧率只在"指定尺寸"那一档才显式给：USB 摄像头不同分辨率支持的
        # 帧率上限差很多（实测 1280x720 只到 10fps，640x480 才有 30fps），
        # 擅自写死 24 会和尺寸冲突，ffmpeg 直接报
        #   Could not set video options
        # 回退档让摄像头用它自己的默认模式，此时不能再塞 -framerate。
        if with_video_size:
            input_args.extend(["-framerate", str(self.fps)])
        input_args.extend(["-i", f"video={self.device}"])
        return [ffmpeg(), "-hide_banner", "-loglevel", "error", "-f", "dshow",
                *input_args, "-an", "-vf",
                # 只等比缩放，**不要 pad**。
                # 以前这里带 pad=宽:高:居中，把黑边烤进了像素里；而
                # VideoWidget.paintEvent 本来就会按图片宽高比居中绘制，
                # 两层留白叠加，画面上就出现很厚的黑框。
                # 现在只保证"长边不超过目标尺寸"，真实宽高比交给 VideoWidget。
                f"scale={self.out_w}:{self.out_h}",
                "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1"]

    def _spawn(self, with_video_size: bool):
        import subprocess
        creation = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
        process = subprocess.Popen(
            self._args(with_video_size), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=creation, bufsize=0)
        self._stderr_buffer = bytearray()
        self._stderr_thread = threading.Thread(
            target=self._drain_stderr, args=(process,), daemon=True,
            name="LocalCameraStderr")
        self._stderr_thread.start()
        return process

    def _drain_stderr(self, process) -> None:
        if process.stderr is None:
            return
        try:
            while True:
                chunk = process.stderr.read(4096)
                if not chunk:
                    return
                with self._stderr_lock:
                    self._stderr_buffer.extend(chunk)
                    if len(self._stderr_buffer) > 8192:
                        del self._stderr_buffer[:-8192]
        except (OSError, ValueError):
            return

    def _stderr_text(self) -> str:
        with self._stderr_lock:
            data = bytes(self._stderr_buffer)
        return data.decode("utf-8", "replace")

    @staticmethod
    def _compact_stderr(stderr: str) -> str:
        return " ".join((stderr or "").split())[-1200:]

    @classmethod
    def _classify_error(cls, stderr: str, device: str) -> str:
        """把 ffmpeg 的 DirectShow 错误映射成用户可执行的处理建议。"""
        raw = cls._compact_stderr(stderr)
        low = raw.lower()
        if "unable to bindtoobject" in low:
            return ("程序所在目录权限受限，无法访问 DirectShow 摄像头。"
                    "请把 CamRelay 移到普通目录（例如 D:\\CamRelay）后重试。"
                    + (f" ffmpeg 原文：{raw}" if raw else ""))
        if ("could not find video device" in low
                or "cannot find video device" in low
                or "no such device" in low):
            return (f"找不到摄像头设备「{device}」，请刷新设备列表并重新选择。"
                    + (f" ffmpeg 原文：{raw}" if raw else ""))
        if ("device already in use" in low or "being used" in low
                or "could not run graph" in low):
            holder = ""
            try:
                holder = camwho.describe()
            except Exception:
                pass
            if holder and holder.startswith("被"):
                return f"摄像头被其他程序占用：{holder}"
            return ("ffmpeg 无法打开摄像头，可能被其他程序占用；"
                    "当前未能确认占用者，请关闭相机/会议软件后重试。"
                    + (f" ffmpeg 原文：{raw}" if raw else ""))
        if "access is denied" in low or "permission denied" in low:
            return ("程序没有访问摄像头的权限，请检查 Windows 摄像头权限，"
                    "并把程序移到普通目录后重试。"
                    + (f" ffmpeg 原文：{raw}" if raw else ""))
        return ("摄像头采集进程异常退出，请刷新设备后重试。"
                + (f" ffmpeg 原文：{raw}" if raw else ""))

    @staticmethod
    def _can_retry_without_size(stderr: str) -> bool:
        low = (stderr or "").lower()
        # 设备不存在、权限受限、真实占用与分辨率协商无关，不做无意义的第二次启动。
        blockers = ("could not find video device", "cannot find video device",
                    "no such device", "unable to bindtoobject",
                    "device already in use", "being used", "access is denied",
                    "permission denied", "could not run graph")
        return not any(item in low for item in blockers)

    def _probe_out_size(self) -> tuple[int, int]:
        """探测摄像头默认输出分辨率，算等比缩放后的目标尺寸。

        为什么不能写死 960x540：USB 摄像头默认多半是 4:3（实测这台是
        640x480）。若把画面 pad 成 16:9，黑边就被"烤"进像素里；而
        VideoWidget.paintEvent 本来就会按图片宽高比居中绘制，两层留白
        叠加就是用户看到的"黑边太多"。所以采集端只做等比缩放、不补边。
        """
        from .ffmpeg_util import ffmpeg
        import subprocess as _sp
        sw, sh = 640, 480
        try:
            r = _sp.run(
                [ffmpeg(), "-hide_banner", "-loglevel", "error",
                 "-f", "dshow", "-list_options", "true",
                 "-i", f"video={self.device}"],
                capture_output=True, timeout=6,
                # 漏了这个，探测那一次会弹出一个黑色控制台窗口一闪而过：
                # 本程序是 GUI 启动（pythonw / windowed exe），任何没有
                # CREATE_NO_WINDOW 的子进程都会新建控制台。
                creationflags=getattr(_sp, "CREATE_NO_WINDOW", 0))
            text = (r.stdout or b"") + (r.stderr or b"")
            m = re.search(rb"min s=(\d+)x(\d+)", text)
            if m:
                sw, sh = int(m.group(1)), int(m.group(2))
        except Exception:
            pass
        scale = min(self.width / sw, self.height / sh, 1.0)
        w = max(2, int(round(sw * scale)) // 2 * 2)
        h = max(2, int(round(sh * scale)) // 2 * 2)
        return w, h

    def start(self):
        self._stop.clear()
        self._with_video_size = True
        self.out_w, self.out_h = self._probe_out_size()
        try:
            self.process = self._spawn(True)
        except OSError as exc:
            self.on_error(f"摄像头采集启动失败：{exc}")
            return False
        # 注意：必须写 target=。漏掉它时 threading 会把可调用对象当成
        # group 参数，抛 "group argument must be None for now" —— 这是
        # "一进摄像头就说被占用"的直接原因：异常被上层统一映射成占用提示。
        self._thread = threading.Thread(target=self._read, daemon=True,
                                        name="LocalCameraCapture")
        self._thread.start()
        return True

    def _finish_process(self, process) -> str:
        try:
            process.wait(timeout=1)
        except Exception:
            try:
                process.terminate()
                process.wait(timeout=1)
            except Exception:
                try:
                    process.kill()
                except Exception:
                    pass
        if self._stderr_thread is not None:
            self._stderr_thread.join(timeout=1)
        return self._stderr_text()

    def _read(self):
        frame_size = self.out_w * self.out_h * 3
        frames = 0
        try:
            while not self._stop.is_set():
                process = self.process
                if process is None or process.stdout is None:
                    return
                stream = process.stdout
                chunks = bytearray(frame_size)
                view = memoryview(chunks)
                offset = 0
                while offset < frame_size and not self._stop.is_set():
                    count = stream.readinto(view[offset:])
                    if not count:
                        break
                    offset += count
                if offset == frame_size:
                    arr = np.frombuffer(chunks, dtype=np.uint8).reshape(
                        self.out_h, self.out_w, 3)
                    frames += 1
                    self.on_frame(arr, self.out_w, self.out_h)
                    continue
                if self._stop.is_set():
                    return
                stderr = self._finish_process(process)
                if (self._with_video_size and frames == 0
                        and self._can_retry_without_size(stderr)):
                    try:
                        self.process = self._spawn(False)
                        self._with_video_size = False
                        continue
                    except OSError as exc:
                        stderr = f"{stderr}\n{exc}"
                self.on_error(self._classify_error(stderr, self.device))
                return
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.on_error(f"摄像头采集失败：{exc}")

    def stop(self):
        self._stop.set()
        process = self.process
        if process is not None and process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=2)
            except Exception:
                process.kill()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=1)
        self.process = None


# --------------------------------------------------------------------------- #
# 连接设置对话框
# --------------------------------------------------------------------------- #
class ServerKeyDialog(QDialog):
    """粘贴 / 生成 ServerKey。"""

    def __init__(self, parent=None, cred: ServerCred | None = None):
        super().__init__(parent)
        self.setWindowTitle("服务器密钥")
        self.setMinimumWidth(620)
        self._cred = cred
        lay = QVBoxLayout(self)

        tip = QLabel(
            "ServerKey 是一串自带服务器地址和加密口令的凭证，粘贴一次即可。\n"
            "发送端用它推流，接收端用它拉流 —— 两边填同一串。"
        )
        tip.setWordWrap(True)
        lay.addWidget(tip)

        self.edit = QTextEdit()
        self.edit.setFixedHeight(90)
        self.edit.setPlaceholderText("CR1-XXXXXXXX-XXXXXXXX-…")
        f = QFont("Consolas", 9)
        self.edit.setFont(f)
        lay.addWidget(self.edit)

        self.info = QLabel("")
        self.info.setWordWrap(True)
        lay.addWidget(self.info)

        row = QHBoxLayout()
        btn_check = QPushButton("校验并解析")
        btn_check.clicked.connect(self._check)
        row.addWidget(btn_check)
        row.addStretch(1)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        row.addWidget(bb)
        lay.addLayout(row)

        if cred:
            self.edit.setPlainText(encode_server_key(cred))
            self._check()

    def _check(self) -> None:
        text = self.edit.toPlainText().strip()
        try:
            c = decode_server_key(text)
        except ValueError as exc:
            self.info.setText(f"× {exc}")
            self.info.setStyleSheet("color:#d9534f")
            return
        self._cred = c
        enc = "已开启" if c.srt_pub_pass else "未开启"
        self.info.setText(
            f"√ 服务器 {c.host}:{c.srt_port}（SRT） / {c.rtsp_port}（RTSP）\n"
            f"   加密：{enc}"
            + (f"　备注：{c.name}" if c.name else "")
        )
        self.info.setStyleSheet("color:#3c9d5c")

    def value(self) -> str:
        return self.edit.toPlainText().strip()


# --------------------------------------------------------------------------- #
# 发送端页
# --------------------------------------------------------------------------- #
class ReleaseDialog(QDialog):
    """勾选要结束的摄像头占用者。

    默认只勾「本程序遗留的 ffmpeg」和「专用相机程序」——结束它们最多丢一段
    没保存的录像；其他程序（QQ / 微信 / 浏览器 / 会议软件）默认不勾，必须由
    用户自己确认，避免误杀正在用的东西。
    """

    def __init__(self, targets: list[dict], parent=None):
        super().__init__(parent)
        self.setWindowTitle("解除摄像头占用")
        self.setMinimumWidth(560)
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(10)
        tip = QLabel(
            "下面这些程序正在使用摄像头。默认只勾选安全的项；\n"
            "其余程序可能正被你使用，结束会丢失未保存的内容，请自行确认。")
        tip.setObjectName("muted")
        tip.setWordWrap(True)
        lay.addWidget(tip)
        self.list = QListWidget()
        self.list.setMinimumHeight(190)
        for t in targets:
            it = QListWidgetItem(
                f"{t['name']}（PID {t['pid']}）— {t['reason']}")
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if t.get("safe") else Qt.Unchecked)
            it.setData(Qt.UserRole, int(t["pid"]))
            self.list.addItem(it)
        lay.addWidget(self.list)
        self.lb_count = QLabel("")
        self.lb_count.setObjectName("subtle")
        lay.addWidget(self.lb_count)
        bb = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        bb.button(QDialogButtonBox.Ok).setText("结束选中")
        bb.button(QDialogButtonBox.Cancel).setText("取消")
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.list.itemChanged.connect(self._update_count)
        self._update_count()

    def _update_count(self, *_a) -> None:
        self.lb_count.setText(f"已勾选 {len(self.pids())} 个")

    def pids(self) -> list[int]:
        out = []
        for i in range(self.list.count()):
            it = self.list.item(i)
            if it.checkState() == Qt.Checked:
                try:
                    out.append(int(it.data(Qt.UserRole)))
                except Exception:
                    continue
        return out


class SendPage(QWidget):
    log_signal = pyqtSignal(str)
    # Recorder 的回调发生在后台线程（没有 Qt 事件循环），
    # 用 QTimer.singleShot 排队是永远不会触发的 —— 必须走信号跨线程投递。
    state_signal = pyqtSignal(str, str)
    remote_status = pyqtSignal(str)
    remote_command = pyqtSignal(object)
    scan_result = pyqtSignal(int, object, object)
    scan_failed = pyqtSignal(int, str)
    archive_result = pyqtSignal(object)
    record_stop_done = pyqtSignal(object)

    def __init__(self, app: "MainWindow"):
        super().__init__()
        self.app = app
        self.recorder: Recorder | None = None
        self.storage: Storage | None = None
        self._pending_segments: list[Path] = []
        self._segment_lock = threading.Lock()
        self._archive_lock = threading.Lock()
        self._record_generation = 0
        self._archive_processing: set[str] = set()
        self._archive_completed: set[str] = set()
        self._maintenance_inflight = False
        self._scan_request_id = 0
        self._scan_button: QPushButton | None = None
        self._stopping_recorder: Recorder | None = None
        self._started_at: float = 0
        # 手动启动时置 True —— 定时器不会把它自动停掉，尊重用户意图
        self._manual: bool = False
        # 远程唤醒状态
        self._watcher: TriggerWatcher | None = None
        self._remote_session: bool = False
        self._remote_deadline: float = 0.0
        self._remote_timer: QTimer | None = None
        # 心跳：云端靠时间戳判断发送端是否还活着，不刷新就会被判失联
        self._hb_timer: QTimer | None = None
        self._build()
        self.log_signal.connect(self._append_log)
        self.state_signal.connect(self._apply_state)
        self.remote_status.connect(self._apply_remote_status)
        self.remote_command.connect(self._apply_remote_command)
        self.scan_result.connect(self._apply_device_scan)
        self.scan_failed.connect(self._on_device_scan_failed)
        self.archive_result.connect(self._on_archive_finished)
        self.record_stop_done.connect(self._on_record_stop_done)

        self._reap = QTimer(self)
        self._reap.timeout.connect(self._reap_segments)
        self._reap.start(8000)

    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 14)
        outer.setSpacing(12)

        # ---------------- 运行状态条 ----------------
        bar = Card()
        bl = QHBoxLayout()
        bl.setSpacing(10)
        self.dot = QLabel("●")
        self.dot.setStyleSheet(
            f"font-size:15px;color:{theme.color('fg.subtle')}")
        bl.addWidget(self.dot)
        self.lb_state = QLabel("空闲")
        self.lb_state.setObjectName("bigState")
        bl.addWidget(self.lb_state)
        self.lb_elapsed = QLabel("")
        self.lb_elapsed.setStyleSheet(
            f"color:{theme.color('fg.muted')};font-family:Consolas,monospace;"
            f"font-size:12px")
        bl.addWidget(self.lb_elapsed)
        bl.addStretch(1)
        self.btn_start = QPushButton("开始录制")
        self.btn_start.setObjectName("primary")
        self.btn_start.setMinimumHeight(36)
        self.btn_start.clicked.connect(lambda: self.start(auto=False))
        bl.addWidget(self.btn_start)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setMinimumHeight(36)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop)
        bl.addWidget(self.btn_stop)
        bar.body.addLayout(bl)
        outer.addWidget(bar)

        # 用网格而不是两列 VBox：同一行的两张卡片会被拉到同高，
        # 不会出现左边比右边高半行、卡片下缘参差不齐的情况。
        grid = QGridLayout()
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(10)
        grid.setColumnStretch(0, 1)
        grid.setColumnStretch(1, 1)
        outer.addLayout(grid, 1)

        # --- 左 1：视频源 ---
        g_cam = Card("视频源")
        btn_scan = QPushButton("刷新设备")
        self._scan_button = btn_scan
        btn_scan.clicked.connect(self.scan_devices)
        g_cam.head_widget(btn_scan)
        btn_free = QPushButton("解除占用")
        btn_free.setToolTip("结束其他正在使用摄像头的程序（遗留的 ffmpeg、"
                            "Windows 相机、设置里的相机预览等）")
        btn_free.clicked.connect(self.release_camera)
        g_cam.head_widget(btn_free)
        self.cb_video = QComboBox()
        self.cb_video.setEditable(True)
        self.cb_audio = QComboBox()
        self.cb_audio.setEditable(True)
        self.chk_audio = QCheckBox("录制声音")
        self.chk_audio.setChecked(True)
        rv = g_cam.row(QLabel("摄像头"), self.cb_video)
        rv.setStretch(1, 1)
        row_a = g_cam.row(QLabel("麦克风"), self.cb_audio, self.chk_audio)
        row_a.setStretch(1, 1)
        grid.addWidget(g_cam, 0, 0)

        # --- 左 2：远程唤醒 ---
        g_remote = Card("远程唤醒", "观看端可叫起这台机器")
        self.dot_remote = g_remote.head_dot()
        self.chk_remote = QCheckBox("允许观看端远程触发直播")
        self.chk_remote.setChecked(True)
        self.chk_remote.setToolTip(
            "开启后本机常驻轮询云端控制服务；别人在接收端输入你的 CamCode\n"
            "并点「请求直播」，这台机器就自动开始录制 + 推流。\n"
            "摄像头平时不用开着，也不用常驻录制。")
        g_remote.add(self.chk_remote)
        self.sp_live_limit = NumericField(30, 1, 180, step=1, suffix=" 分钟")
        self.sp_live_limit.setToolTip(
            "被远程触发时自动停止的时间上限，到点自动结束并保留录像。\n"
            "本地手动开始不受此限制。")
        self.chk_live_limit = QCheckBox("到时自动停止")
        self.chk_live_limit.setChecked(True)
        r1 = g_remote.row(QLabel("单场上限"), self.sp_live_limit,
                          self.chk_live_limit, 1)
        r1.setStretch(1, 0)
        self.lb_remote = QLabel("未启动")
        self.lb_remote.setObjectName("subtle")
        self.lb_remote.setWordWrap(True)
        g_remote.add(self.lb_remote)
        grid.addWidget(g_remote, 1, 0)

        # --- 右 1：直播到云端 ---
        g_push = Card("直播到云端")
        self.chk_push = QCheckBox("录制同时推流到云端")
        self.chk_push.setChecked(False)
        g_push.add(self.chk_push)
        # 上传码率 = 云端流量的唯一决定因素。MediaMTX 只转发不转码，
        # 推流码率多少，云端就往观看端发多少。
        self.cb_bitrate = QComboBox()
        self.cb_bitrate.addItems([
            "600 kbps（省流量，≈290 MB/时）",
            "800 kbps（均衡，≈380 MB/时）",
            "900 kbps（推荐，≈420 MB/时）",
            "1200 kbps（清晰优先，≈555 MB/时）",
            "1500 kbps（高码率，≈685 MB/时）",
        ])
        self.cb_bitrate.setCurrentIndex(2)
        self.cb_bitrate.setToolTip(
            "这就是云端给观看端下发的码率（MediaMTX 只转发不转码）。\n"
            "按 1 人观看估算：900k ≈ 420 MB/时，一天连续 8 小时 ≈ 3.3 GB，\n"
            "30 天 ≈ 98 GB。两个人同时看就是两倍。")
        rb = g_push.row(QLabel("上传码率"), self.cb_bitrate)
        rb.setStretch(1, 1)
        self.lb_traffic = QLabel("")
        self.lb_traffic.setStyleSheet(f"color:{theme.color('accent.fg')}")
        self.lb_traffic.setWordWrap(True)
        g_push.add(self.lb_traffic)
        grid.addWidget(g_push, 0, 1)

        # --- 右 2：本机 CamCode ---
        g_code = Card("本机 CamCode", "接收端靠它找到你")
        self.ed_cam = QLineEdit()
        self.ed_cam.setPlaceholderText("如 K7M2-9QXA")
        self.ed_cam.setFont(QFont("Consolas", 12))
        self.ed_cam.setMinimumHeight(30)
        btn_gen = QPushButton("随机生成")
        btn_gen.clicked.connect(self._gen_cam)
        btn_copy = QPushButton("复制")
        btn_copy.clicked.connect(self._copy_cam)
        g_code.head_widget(btn_copy)
        g_code.head_widget(btn_gen)
        g_code.add(self.ed_cam)
        lb_code_hint = QLabel("把这串告诉对方，对方在「观看 · 回放」页填进去就能看到你")
        lb_code_hint.setObjectName("subtle")
        lb_code_hint.setWordWrap(True)
        g_code.add(lb_code_hint)
        grid.addWidget(g_code, 1, 1)
        self.ed_cam.editingFinished.connect(self._on_cam_edited)
        self.cb_bitrate.currentIndexChanged.connect(self._update_traffic_label)

        # --- 右 3：录制参数 ---
        g_rec = Card("录制参数")
        self.cb_res = QComboBox()
        self.cb_res.addItems(["640x480", "1280x720", "1920x1080"])
        self.cb_res.setCurrentText("1280x720")
        self.cb_fps = QComboBox()
        self.cb_fps.addItems(["15", "25", "30"])
        self.cb_fps.setCurrentText("30")
        rr = g_rec.row(QLabel("分辨率"), self.cb_res, QLabel("帧率"),
                       self.cb_fps)
        rr.setStretch(1, 1)
        rr.setStretch(3, 1)
        rr.setSpacing(8)
        self.sp_crf = NumericField(23, 18, 34, step=1)
        self.sp_crf.setToolTip(
            "只影响本地录像体积与画质，不影响云端流量"
            "（流量由「上传码率」决定）。\n"
            "23 约 300-500 MB/小时（720p 实景），画质接近原始。")
        self.sp_seg = NumericField(60, 1, 360, step=1, suffix=" 分钟")
        rr2 = g_rec.row(QLabel("画质 CRF"), self.sp_crf, QLabel("分段"),
                        self.sp_seg)
        rr2.setStretch(1, 1)
        rr2.setStretch(3, 1)
        self.ed_dir = QLineEdit()
        btn_dir = QPushButton("选择…")
        btn_dir.clicked.connect(self._pick_dir)
        g_rec.add(QLabel("保存目录"))
        rd = g_rec.row(self.ed_dir, btn_dir)
        rd.setStretch(0, 1)
        rd.setSpacing(8)
        grid.addWidget(g_rec, 2, 1)

        # ---------------- 左 3：定时跟随 + 磁盘 ----------------
        foot = Card("存储与清理", "定时跟随 · 磁盘水位")
        self.chk_follow = QCheckBox("按定时规则自动开始 / 停止")
        self.chk_follow.setChecked(True)
        self.chk_follow.setToolTip(
            "勾选后，命中的定时规则会自动开始录制（并按规则决定是否推流）；"
            "时段结束后自动停止。手动点击开始 / 停止优先。")
        foot.add(self.chk_follow)
        self.lb_rule = QLabel("")
        self.lb_rule.setObjectName("subtle")
        self.lb_rule.setWordWrap(True)
        foot.add(self.lb_rule)
        self.lb_disk = QLabel("磁盘：—")
        self.lb_disk.setObjectName("subtle")
        foot.add(self.lb_disk)
        self.lb_usage = QLabel("")
        self.lb_usage.setObjectName("subtle")
        self.lb_usage.setWordWrap(True)
        foot.add(self.lb_usage)
        grid.addWidget(foot, 2, 0)
        # 卡片被拉高时内容贴顶，不要在卡片里居中留白
        for _c in (g_cam, g_push, g_remote, g_code, foot, g_rec):
            _c.body.addStretch(1)

        self.chk_remote.toggled.connect(self._on_remote_toggled)

        self._ui_timer = QTimer(self)
        self._ui_timer.timeout.connect(self._update_elapsed)
        self._ui_timer.start(1000)
        self._disk_timer = QTimer(self)
        self._disk_timer.timeout.connect(self._update_disk)
        self._disk_timer.start(10000)

    def _update_elapsed(self) -> None:
        if self.recorder is not None and self._started_at:
            sec = int(time.time() - self._started_at)
            h, rem = divmod(sec, 3600)
            m, s = divmod(rem, 60)
            self.lb_elapsed.setText(f"已录制 {h:02d}:{m:02d}:{s:02d}")
        elif self.lb_elapsed.text():
            self.lb_elapsed.setText("")

    def refresh_colors(self) -> None:
        """换主题后重刷按颜色写死的提示。"""
        self.lb_traffic.setStyleSheet(f"color:{theme.color('accent.fg')}")
        self.lb_elapsed.setStyleSheet(
            f"color:{theme.color('fg.muted')};font-family:Consolas,monospace;"
            f"font-size:12px")
        self.lb_disk.setStyleSheet(f"color:{theme.color('fg.subtle')}")
        self.lb_usage.setStyleSheet(f"color:{theme.color('fg.subtle')}")
        self.lb_rule.setStyleSheet(f"color:{theme.color('fg.subtle')}")
        if self.recorder is None:
            self._apply_state("idle", self.lb_state.text() or "空闲")
        remote = self.lb_remote.text()
        col = theme.color("success.fg") if remote.startswith("监听中") \
            else theme.color("fg.subtle")
        self.lb_remote.setStyleSheet(f"color:{col}")
        self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")

    # ------------------------------------------------------------------ #
    def _own_pids(self) -> set[int]:
        """本程序自己占着相机的进程（正在录制的那只 ffmpeg）。"""
        mine: set[int] = set()
        try:
            p = getattr(self.recorder, "_proc", None)
            if p is not None and p.poll() is None:
                mine.add(p.pid)
        except Exception:
            pass
        return mine

    def release_camera(self) -> None:
        """主动解除摄像头占用。

        安全前提（照做别改）：
        * 只结束**用户逐个勾选**的进程，绝不按名字批量杀；
        * 候选里默认只勾本程序遗留的 ffmpeg 与专用相机程序；
        * 真正动手前 camwho.release_pids 还会再复核一遍：系统关键进程、
          不属于当前用户的进程、以及本程序自己的进程一律跳过；
        * 结束后复查，仍被占用就把原因写进日志，不反复尝试。
        """
        mine = self._own_pids()
        try:
            targets = camwho.holder_targets(mine)
        except Exception as exc:
            QMessageBox.warning(self, "解除占用", f"检测失败：{exc}")
            return
        if not targets:
            QMessageBox.information(
                self, "解除占用",
                "没有检测到其他程序占用摄像头。\n\n"
                "如果仍然打不开，把 USB 拔插一次最有效。")
            return
        dlg = ReleaseDialog(targets, self)
        if dlg.exec_() != QDialog.Accepted:
            return
        pids = dlg.pids()
        if not pids:
            return
        r = camwho.release_pids(pids, mine)
        if r["killed"]:
            self._append_log("[camera] 已结束：" + "、".join(r["killed"]))
        if r["skipped"]:
            self._append_log("[camera] 跳过（不安全）：" + "、".join(r["skipped"]))
        if r["failed"]:
            self._append_log("[camera] 结束失败（可能权限不足）："
                             + "、".join(r["failed"]))
        # 复查一下到底放开没有，别只报"已结束"就当成功
        def _verify() -> None:
            try:
                still = camwho.holder_targets(self._own_pids())
            except Exception:
                still = []
            if still:
                self._append_log("[camera] 摄像头仍被占用：" + camwho.describe())
            else:
                self._append_log("[camera] 摄像头已释放，可以重新开始录制")
            self.scan_devices()
        QTimer.singleShot(700, _verify)

    def _pick_dir(self) -> None:
        d = QFileDialog.getExistingDirectory(self, "选择录制保存目录",
                                             self.ed_dir.text() or str(Path.home()))
        if d:
            self.ed_dir.setText(d)
            self._update_disk()

    def _update_disk(self) -> None:
        d = self.ed_dir.text().strip()
        if not d:
            return
        try:
            base = Path(d)
            # 目录还没建时退到最近的已存在祖先
            probe = base
            while not probe.exists() and probe != probe.parent:
                probe = probe.parent
            usage = shutil.disk_usage(str(probe))
            free_gb = usage.free / (1024 ** 3)
            total_gb = usage.total / (1024 ** 3)
            self.lb_disk.setText(f"磁盘：{free_gb:.1f} / {total_gb:.1f} GB 可用")
            if free_gb < self.app.schedule.min_free_gb:
                self.lb_disk.setStyleSheet("color:#d9534f;font-weight:bold")
            else:
                self.lb_disk.setStyleSheet("color:#9aa3b0")
            if base.is_dir():
                st = Storage(d)
                used = st.total_size_gb()
                n = len(st.scan())
                self.lb_usage.setText(f"　本目录录像：{n} 个文件，{used:.2f} GB")
            else:
                self.lb_usage.setText("　（目录尚不存在，开始录制后自动创建）")
        except OSError:
            self.lb_disk.setText("磁盘：读取失败")

    def _bitrate_kbps(self) -> int:
        """从下拉框文本里抠出 kbps 数字（"900 kbps（推荐…）" → 900）。"""
        txt = self.cb_bitrate.currentText()
        head = txt.split("kbps")[0].strip()
        try:
            return int(head)
        except ValueError:
            return 900

    def _update_traffic_label(self) -> None:
        """把「上传码率」翻译成用户真正关心的流量账。

        MediaMTX 只转发不转码，所以：
          云端出流码率 == 推流码率
          每小时流量 ≈ 码率 / 8 * 3600 = 码率 * 450 字节
        """
        kb = self._bitrate_kbps()
        # 实测（_test_traffic.py）：900k 视频 + 64k 音频，云端入流 1011 kbps、
        # 出流 978 kbps → 出流≈入流，即「云端流量 = 上传码率」。
        # 420 MB/时 是 900k 档的实测值；估算按 (视频+音频) 计，误差 <3%。
        mb_h = (kb + 64) * 3600 / 8 / 1024     # MB/小时（单个观看者）
        gb_d8 = mb_h * 8 / 1024                 # 一天看 8 小时
        gb_30 = gb_d8 * 30                      # 30 天同口径
        self.lb_traffic.setText(
            f"≈ {mb_h:.0f} MB/时　看8小时/天×30天 ≈ {gb_30:.0f} GB")
        # 录音体积独立于推流：本地 crf 决定，这里只提示一句
        self.lb_traffic.setToolTip(
            f"单个观看者：每小时约 {mb_h:.0f} MB，每天看 8 小时约 {gb_d8:.1f} GB，"
            f"30 天约 {gb_30:.0f} GB。\n"
            "两个人同时观看就是两倍。云端流量按「推流码率 × 观看时长」计。")

    def _gen_cam(self) -> None:
        code = new_camcode()
        self.ed_cam.setText(code)
        self._copy_cam()
        if self.chk_remote.isChecked():
            self.start_remote_watch()

    def _copy_cam(self) -> None:
        code = self.ed_cam.text().strip()
        if code:
            QApplication.clipboard().setText(code)
            self._append_log(f"[ui] 已复制 CamCode：{code}")

    def scan_devices(self) -> None:
        """在后台用 ffmpeg -list_devices 枚举 dshow 设备。"""
        from .ffmpeg_util import ffmpeg
        import subprocess

        self._scan_request_id += 1
        request_id = self._scan_request_id
        ffmpeg_path = ffmpeg()
        self._append_log("[scan] 正在扫描摄像头和麦克风…")

        def work() -> None:
            creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            try:
                r = subprocess.run(
                    [ffmpeg_path, "-hide_banner", "-list_devices", "true",
                     "-f", "dshow", "-i", "dummy"],
                    capture_output=True, timeout=20, creationflags=creation)
                text = (r.stdout + r.stderr).decode("utf-8", "replace")
                videos, audios = self._parse_devices(text)
                self.scan_result.emit(request_id, videos, audios)
            except Exception as exc:  # noqa: BLE001
                self.scan_failed.emit(request_id, f"{type(exc).__name__}: {exc}")

        threading.Thread(target=work, daemon=True, name="DeviceScan").start()

    @staticmethod
    def _parse_devices(text: str) -> tuple[list[str], list[str]]:
        """解析 ffmpeg dshow 输出，不触碰 Qt 控件。"""
        import re
        videos: list[str] = []
        audios: list[str] = []
        section = None
        for line in text.splitlines():
            if "DirectShow video devices" in line:
                section = "v"
                continue
            if "DirectShow audio devices" in line:
                section = "a"
                continue
            if "Alternative name" in line:
                continue
            m = re.search(r'"(.+?)"', line)
            if not m:
                continue
            name = m.group(1)
            if "(audio)" in line:
                audios.append(name)
            elif "(video)" in line or "(none)" in line:
                videos.append(name)
            elif section == "v":
                videos.append(name)
            elif section == "a":
                audios.append(name)
        return videos, audios

    @staticmethod
    def _restore_combo(cb: QComboBox, values: list[str], current: str) -> None:
        """刷新设备列表但保留用户当前输入，避免旧结果覆盖录制参数。"""
        cb.blockSignals(True)
        try:
            cb.clear()
            cb.addItems(values)
            if current:
                if cb.findText(current) < 0:
                    cb.addItem(current)
                cb.setCurrentText(current)
        finally:
            cb.blockSignals(False)
        if current:
            SendPage._set_combo_text(cb, current)

    def _apply_device_scan(self, request_id: int,
                           videos: list[str], audios: list[str]) -> None:
        if request_id != self._scan_request_id:
            return
        current_video = self.cb_video.currentText().strip()
        current_audio = self.cb_audio.currentText().strip()
        self._restore_combo(self.cb_video, videos, current_video)
        self._restore_combo(self.cb_audio, audios, current_audio)
        if not current_video:
            self._pick_preferred_devices()
        self._append_log(f"[scan] 摄像头 {self.cb_video.count()} 个，麦克风 "
                         f"{self.cb_audio.count()} 个")

    def _on_device_scan_failed(self, request_id: int, message: str) -> None:
        if request_id == self._scan_request_id:
            self._append_log(f"[scan] 失败：{message}")

    @staticmethod
    def _set_combo_text(cb: QComboBox, text: str) -> None:
        """给可编辑下拉设值，并把光标挪到开头。

        QComboBox 可编辑时内部是个 QLineEdit，setCurrentText 之后
        光标停在末尾，宽不够时视图会滚到右边，看起来像「克风 (1080P…」
        这种左边被吃掉的样子。把光标复位就能从头显示。
        """
        cb.setCurrentText(text)
        le = cb.lineEdit()
        if le is not None:
            le.setCursorPosition(0)
        cb.setToolTip(text)

    def _pick_preferred_devices(self) -> None:
        """自动挑对默认设备。

        踩过的坑：本机有三个录音设备，ffmpeg 枚举第一个是
        「麦克风阵列 (UU远程虚拟音频设备)」——网易 UU 加速器的虚拟声卡，
        选它录出来是静音。必须优先选和摄像头同名的那个 USB 麦克风。
        """
        # 视频：优先带 "USB Camera" / "Camera" 的，别选虚拟摄像头
        vid_names = [self.cb_video.itemText(i) for i in range(self.cb_video.count())]
        for name in vid_names:
            low = name.lower()
            if "camera" in low and "virtual" not in low and "uu" not in low:
                self._set_combo_text(self.cb_video, name)
                break

        # 音频：优先与摄像头同名的（同一 USB 复合设备的麦克风）
        cur_video = self.cb_video.currentText()
        aud_names = [self.cb_audio.itemText(i) for i in range(self.cb_audio.count())]
        if not aud_names:
            return
        best = None
        # 1) 名字里包含摄像头名的主干（如 "1080P USB Camera"）
        stem = cur_video.split("(")[-1].split(")")[0] if "(" in cur_video else cur_video
        for name in aud_names:
            if stem and stem.lower() in name.lower():
                best = name
                break
        # 2) 退而求其次：名字里带 Camera 的
        if best is None:
            for name in aud_names:
                if "camera" in name.lower():
                    best = name
                    break
        # 3) 排除已知虚拟设备
        if best is None:
            for name in aud_names:
                low = name.lower()
                if not any(k in low for k in ("virtual", "uu", "steam", "vb-audio", "voicemeeter")):
                    best = name
                    break
        if best:
            self._set_combo_text(self.cb_audio, best)

    # ------------------------------------------------------------------ #
    def set_busy(self, busy: bool) -> None:
        self.btn_start.setEnabled(not busy)
        self.btn_stop.setEnabled(busy)

    def start(self, auto: bool = False, force_push: bool | None = None) -> None:
        if self._stopping_recorder is not None:
            self._append_log("[ui] 正在释放摄像头，请稍后再开始")
            return
        cfg = self.app.cfg
        cred = cfg.cred()
        camcode = normalize_camcode(self.ed_cam.text())

        push_wanted = self.chk_push.isChecked() if force_push is None else force_push
        if self.chk_push.isChecked() != push_wanted and force_push is not None:
            self.chk_push.setChecked(push_wanted)

        if push_wanted:
            if cred is None:
                QMessageBox.warning(self, "缺少服务器密钥",
                                    "要推流请先在上方「服务器」里填写 ServerKey。")
                return
            if not is_valid_camcode(camcode):
                QMessageBox.warning(self, "CamCode 无效",
                                    "CamCode 应为 8 位（不含 0/O/1/I/L），如 K7M2-9QXA。")
                return
            if not cred.srt_pub_pass:
                QMessageBox.warning(
                    self, "服务器未开启加密",
                    "这个 ServerKey 里没有 SRT 加密口令。\n"
                    "推流会被服务器以「passphrase not provided by client」拒绝。")
                return

        out_dir = self.ed_dir.text().strip() or cfg.record_dir
        w, h = (int(x) for x in self.cb_res.currentText().split("x"))
        opts = RecordOptions(
            device_video=self.cb_video.currentText().strip() or "1080P USB Camera",
            device_audio=self.cb_audio.currentText().strip() or "麦克风 (1080P USB Camera-Audio)",
            width=w, height=h, fps=int(self.cb_fps.currentText()),
            crf=self.sp_crf.value(),
            segment_seconds=self.sp_seg.value() * 60,
            out_dir=out_dir,
            has_audio=self.chk_audio.isChecked(),
            push_bitrate_k=self._bitrate_kbps(),
        )
        self.storage = Storage(out_dir, cfg.disk_min_free_gb)
        self._record_generation += 1
        record_generation = self._record_generation
        self.recorder = Recorder(
            opts,
            on_log=lambda s, gen=record_generation: self._record_log(gen, s),
            on_segment=self._enqueue_segment,
            on_state=lambda st, msg, gen=record_generation:
                self._on_state(gen, st, msg),
        )
        self._started_at = time.time()
        self._manual = not auto
        self.set_busy(True)
        self.recorder.start(cred, self.ed_cam.text().strip(), push=push_wanted)
        tag = "（自动·定时规则）" if auto else ""
        push_desc = "＋推流" if push_wanted else "（不推流）"
        self._append_log(f"[ui] 开始录制{tag} {push_desc} → {out_dir}")

    def _record_log(self, generation: int, message: str) -> None:
        if generation == self._record_generation:
            self.log_signal.emit(message)

    def _enqueue_segment(self, p: Path) -> None:
        p = Path(p)
        key = str(p)
        with self._segment_lock:
            if key in self._archive_completed or key in self._archive_processing:
                return
            if p not in self._pending_segments:
                self._pending_segments.append(p)

    def _reap_segments(self, force: bool = False) -> None:
        """异步归档 TS 并清理水位，停止/定时器/退出不会重复处理。"""
        storage = self.storage
        if storage is None:
            return
        with self._archive_lock:
            if self._maintenance_inflight:
                return
            self._maintenance_inflight = True
        candidates: list[Path] = []
        now = time.time()
        with self._segment_lock:
            for p in list(self._pending_segments):
                key = str(p)
                if key in self._archive_processing or key in self._archive_completed:
                    continue
                try:
                    age = now - p.stat().st_mtime
                except OSError:
                    self._pending_segments.remove(p)
                    continue
                if not force and age < 12:
                    continue
                self._pending_segments.remove(p)
                self._archive_processing.add(key)
                candidates.append(p)
        sched = self.app.schedule
        keep_days = sched.keep_days
        min_free_gb = sched.min_free_gb

        def work() -> None:
            # 每条结果：(源文件, 三态, MP4 或空, 原因)。三态必须区分，
            # 否则空片段会被当成失败反复排队，形成无限重试。
            results: list[tuple[str, str, str, str, bool]] = []
            deleted: list[Path] = []
            error = ""
            try:
                storage.min_free_gb = min_free_gb
                for p in candidates:
                    try:
                        r = storage.archive_segment(p)
                        results.append((str(p), r.status,
                                        str(r.mp4) if r.mp4 else "",
                                        r.reason, r.final))
                    except Exception as exc:  # noqa: BLE001
                        # 异常本身也可能是偶发 IO，按失败计一次，不立刻放弃
                        results.append((str(p), "failed", "",
                                        f"{type(exc).__name__}: {exc}", False))
                        error = f"{type(exc).__name__}: {exc}"
                deleted = storage.enforce_watermark(keep_days)
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
            self.archive_result.emit({
                "results": results,
                "deleted": [str(p) for p in deleted],
                "error": error,
            })

        threading.Thread(target=work, daemon=True, name="StorageMaintenance").start()

    def _on_archive_finished(self, payload: dict) -> None:
        with self._segment_lock:
            for item in payload.get("results", []):
                path, status = item[0], item[1]
                final = item[4] if len(item) > 4 else False
                self._archive_processing.discard(path)
                p = Path(path)
                if status == "ok" or status == "skipped" or final:
                    # 成功、无需归档、以及已达重试上限的坏片段都不再排队
                    self._archive_completed.add(path)
                elif p.exists() and p not in self._pending_segments:
                    self._pending_segments.append(p)
        for item in payload.get("results", []):
            path, status, mp4 = item[0], item[1], item[2]
            reason = item[3] if len(item) > 3 else ""
            final = item[4] if len(item) > 4 else False
            p = Path(path)
            if status == "ok":
                try:
                    size = Path(mp4).stat().st_size / 1048576
                    self._append_log(f"[store] 归档 {Path(mp4).name}  {size:.1f} MB")
                except OSError:
                    self._append_log(f"[store] 归档完成 {Path(mp4).name}")
            elif status == "skipped":
                self._append_log(f"[store] 跳过 {p.name}：{reason or '无需归档'}")
            elif final:
                self._append_log(
                    f"[store] 放弃归档 {p.name}：{reason or '原因未知'}"
                    f"（已连续失败，不再重试）")
            else:
                self._append_log(f"[store] 归档失败 {p.name}：{reason or '原因未知'}")
        for path in payload.get("deleted", []):
            self._append_log(f"[store] 删除旧录像 {Path(path).name}（后台清理）")
        if payload.get("error"):
            self._append_log(f"[store] 后台维护失败：{payload['error']}")
        with self._archive_lock:
            self._maintenance_inflight = False

    def _stop_recorder_worker(self, recorder: Recorder) -> None:
        error = ""
        try:
            recorder.stop()
        except Exception as exc:  # noqa: BLE001
            error = f"{type(exc).__name__}: {exc}"
        self.record_stop_done.emit(error)

    def _on_record_stop_done(self, error: str) -> None:
        if self._stopping_recorder is not None:
            self._stopping_recorder = None
        if error:
            self._append_log(f"[recorder] 停止后台回收失败：{error}")
        self._reap_segments(force=True)

    def _on_state(self, generation: int, st: str, msg: str) -> None:
        # 可能在 recorder 后台线程被调用 → 只发信号，不碰控件
        if generation == self._record_generation:
            self.state_signal.emit(st, msg)

    def _apply_state(self, st: str, msg: str) -> None:
        key = {"recording": "success.fg", "reconnecting": "attention.fg",
               "error": "danger.fg"}.get(st, "fg.muted")
        col = theme.color(key)
        self.lb_state.setText(f"{msg}")
        self.lb_state.setStyleSheet(f"color:{col}")
        self.dot.setStyleSheet(f"font-size:15px;color:{col}")

    def _apply_remote_status(self, text: str) -> None:
        self.lb_remote.setText(text)
        col = theme.color("attention.fg")
        self.lb_remote.setStyleSheet(f"color:{col}")
        self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")

    def _append_log(self, s: str) -> None:
        self.app.console.append("send", s)

    def stop(self) -> None:
        recorder = self.recorder
        self.recorder = None
        self._record_generation += 1
        if recorder is not None:
            if self._stopping_recorder is None:
                self._stopping_recorder = recorder
                threading.Thread(
                    target=self._stop_recorder_worker,
                    args=(recorder,), daemon=True,
                    name="RecorderStop").start()
        elif self._stopping_recorder is None:
            self._reap_segments(force=True)
        self._manual = False
        self._remote_session = False
        self._stop_heartbeat()
        if self._remote_timer:
            self._remote_timer.stop()
            self._remote_timer = None
        self.set_busy(False)
        self._apply_state("stopped", "已停止")
        self.lb_elapsed.setText("")
        self._append_log("[ui] 已停止，后台释放摄像头并归档")

    # ------------------------------------------------------------------ #
    # 定时调度回调（由主窗口的 Scheduler 驱动）
    # ------------------------------------------------------------------ #
    def on_schedule_change(self, should_record: bool, should_push: bool, desc: str) -> None:
        """定时规则状态变化时被调用 —— 自动开/停。"""
        if not self.chk_follow.isChecked():
            self.lb_rule.setText(f"定时规则：{desc or '无'}（未启用手动跟随）")
            return
        self.lb_rule.setText(f"定时规则：{desc or '无'}")
        running = self.recorder is not None
        if should_record and not running:
            self._append_log(f"[auto] 定时规则命中：{desc} —— 自动开始")
            self.start(auto=True, force_push=should_push)
        elif not should_record and running and not self._manual:
            self._append_log("[auto] 定时时段结束 —— 自动停止")
            self.stop()

    # ------------------------------------------------------------------ #
    # 远程唤醒：常驻轮询云端控制服务，收到 trigger 就自己开播
    # ------------------------------------------------------------------ #
    def start_remote_watch(self) -> None:
        """按 ServerKey + CamCode 启动长轮询。配置不全就静默跳过。"""
        cred = self.app.cfg.cred()
        cam = normalize_camcode(self.ed_cam.text())
        if not self.chk_remote.isChecked():
            self.stop_remote_watch("已关闭")
            return
        if cred is None or not is_valid_camcode(cam):
            self.lb_remote.setText("需要先填服务器密钥和有效 CamCode")
            col = theme.color("attention.fg")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            return
        if self._watcher and self._watcher.camcode == cam \
                and self._watcher.identity == (cred.host, cred.ctrl_port,
                                               cred.pub_user, cred.pub_pw):
            return                                  # 已经在听同一条
        self.stop_remote_watch("")
        self._watcher = TriggerWatcher(
            cred, cam,
            on_command=self._on_remote_command,
            on_error=self._on_remote_error,
        )
        self._watcher.start()
        self.lb_remote.setText(f"监听中（{cam}）")
        col = theme.color("success.fg")
        self.lb_remote.setStyleSheet(f"color:{col}")
        self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
        self._append_log(f"[remote] 开始监听云端命令 camcode={cam}")

    def stop_remote_watch(self, text: str = "已停止") -> None:
        if self._watcher:
            self._watcher.stop()
            self._watcher = None
        if text:
            self.lb_remote.setText(text)
            col = theme.color("fg.subtle")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")

    def _on_remote_toggled(self, on: bool) -> None:
        if on:
            self.start_remote_watch()
        else:
            self.stop_remote_watch("已关闭")

    def _on_cam_edited(self) -> None:
        """CamCode 改了要让监听换目标，否则还在听旧的那条。"""
        if self.chk_remote.isChecked():
            self.start_remote_watch()

    def _on_remote_error(self, msg: str) -> None:
        # 后台线程 → 只发信号，不碰控件
        self.remote_status.emit(f"! {msg}")

    def _on_remote_command(self, cmd: dict) -> None:
        """后台线程收到命令 → 丢回主线程执行。"""
        self.remote_command.emit(dict(cmd))

    def _apply_remote_command(self, cmd: dict) -> None:
        """主线程处理云端命令。"""
        action = cmd.get("action")
        cmd_id = str(cmd.get("cmd_id") or "")
        cam = normalize_camcode(self.ed_cam.text())
        if action == "start":
            minutes = int(cmd.get("duration_min") or 30)
            push = bool(cmd.get("push", True))
            self._append_log(f"[remote] 收到开播请求：{minutes} 分钟，"
                             f"{'含推流' if push else '仅本地录制'}")
            recorder = self.recorder
            if recorder is None:
                self._remote_session = True
                self._remote_deadline = time.time() + minutes * 60
                self.start(auto=True, force_push=push)
                recorder = self.recorder
                if recorder is None:
                    self._remote_session = False
                    self._ack("error", "启动失败（检查设备与凭证）", cmd_id)
                    return
                self._arm_remote_stop(minutes)
            elif push and not bool(getattr(recorder, "push_enabled", False)):
                try:
                    changed = recorder.set_push(True)
                    if changed is False:
                        self._ack("error", "录制继续，推流启动失败（凭证或推流配置无效）", cmd_id)
                        return
                except Exception as exc:  # noqa: BLE001
                    self._append_log(f"[remote] 开启推流失败：{exc}")
                    self._ack("error", f"录制继续，推流启动失败：{exc}", cmd_id)
                    return
            push_state = bool(getattr(recorder, "push_enabled", False))
            detail = f"录制中；推流{'已开启' if push_state else '未开启'}"
            self._ack("live", detail, cmd_id)
        elif action == "stop":
            stop_record = bool(cmd.get("stop_record", True))
            stop_push = bool(cmd.get("stop_push", True))
            self._append_log(
                f"[remote] 收到停止请求：录制={'停' if stop_record else '留'}，"
                f"推流={'停' if stop_push else '留'}")
            recorder = self.recorder
            if recorder is not None:
                if stop_record:
                    self.stop()
                elif stop_push:
                    try:
                        changed = recorder.set_push(False)
                        if changed is False:
                            self._ack("error", "推流停止失败", cmd_id)
                            return
                    except Exception as exc:  # noqa: BLE001
                        self._ack("error", f"推流停止失败：{exc}", cmd_id)
                        return
            running = self.recorder is not None
            push_state = bool(getattr(self.recorder, "push_enabled", False)) \
                if running else False
            self._ack("live" if running else "stopped",
                      f"录制{'中' if running else '已停止'}；推流"
                      f"{'已开启' if push_state else '未开启'}", cmd_id)

    def _ack(self, stage: str, detail: str, cmd_id: str) -> None:
        cred = self.app.cfg.cred()
        cam = normalize_camcode(self.ed_cam.text())
        if cred is None or not cam:
            return
        # 上报很快，但仍放后台，别卡住 UI
        threading.Thread(
            target=lambda: ControlClient(cred).ack(cam, stage, detail, cmd_id),
            daemon=True).start()

    def _arm_remote_stop(self, minutes: int) -> None:
        """到点自动停止（用户可关掉这个行为）。"""
        if not self.chk_live_limit.isChecked():
            return
        limit = min(minutes, self.sp_live_limit.value()) if minutes \
            else self.sp_live_limit.value()
        self._remote_timer = QTimer(self)
        self._remote_timer.setSingleShot(True)
        self._remote_timer.timeout.connect(
            lambda: self._remote_timeout(limit))
        self._remote_timer.start(int(limit * 60 * 1000))
        self._append_log(f"[remote] {limit} 分钟后自动停止（上限）")
        self._start_heartbeat()

    def _start_heartbeat(self) -> None:
        """每 30 秒向云端报告一次「还在直播」。

        云端只靠 ack 的时间戳判断发送端是否活着。如果只在开播时回报一次，
        超过 90 秒没动静就被判成失联 —— 明明在正常推流却被标成「已失联」。
        """
        self._stop_heartbeat()
        self._hb_timer = QTimer(self)
        self._hb_timer.timeout.connect(self._heartbeat)
        self._hb_timer.start(30 * 1000)

    def _stop_heartbeat(self) -> None:
        if self._hb_timer is not None:
            self._hb_timer.stop()
            self._hb_timer = None

    def _heartbeat(self) -> None:
        if not self._remote_session or self.recorder is None:
            self._stop_heartbeat()
            return
        self._ack("live", "", "")

    def _remote_timeout(self, minutes: int) -> None:
        if not self._remote_session:
            return
        self._append_log(f"[remote] 已达单场上限 {minutes} 分钟 —— 自动停止")
        self._remote_session = False
        self.stop()
        self._ack("stopped", f"达到单场上限 {minutes} 分钟", "")


# --------------------------------------------------------------------------- #
# 接收端页
# --------------------------------------------------------------------------- #
class ViewPage(QWidget):
    log_signal = pyqtSignal(str)
    # Player 的回调都在后台线程里，Qt 控件必须在主线程碰 → 一律走信号。
    frame_signal = pyqtSignal(int, object, int, int)
    stats_signal = pyqtSignal(int, object)
    state_signal = pyqtSignal(int, str, str)
    player_start_done = pyqtSignal(int, str)
    local_frame_signal = pyqtSignal(int, object, int, int)
    local_state_signal = pyqtSignal(int, str)
    remote_result = pyqtSignal(object, str, int)
    remote_state = pyqtSignal(object)

    def __init__(self, app: "MainWindow"):
        super().__init__()
        self.app = app
        self.player: Player | None = None
        self._player_generation = 0
        self._player_lock = threading.Lock()
        self._local_generation = 0
        self._local_capture = None
        self._auto_played = False
        self._build()
        self.log_signal.connect(self._append_log)
        self.frame_signal.connect(self._on_frame)
        self.stats_signal.connect(self._on_stats)
        self.state_signal.connect(self._apply_player_state)
        self.player_start_done.connect(self._on_player_start_done)
        self.local_frame_signal.connect(self._on_local_frame)
        self.local_state_signal.connect(self._on_local_state)
        self.remote_result.connect(self._on_wake_result)
        self.remote_state.connect(self._apply_remote_state)

    def _build(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 14)
        outer.setSpacing(14)

        left = QVBoxLayout()
        left.setSpacing(10)

        statebar = Card()
        sl = QHBoxLayout()
        sl.setSpacing(10)
        self.dot = QLabel("●")
        self.dot.setStyleSheet(
            f"font-size:15px;color:{theme.color('fg.subtle')}")
        sl.addWidget(self.dot)
        self.lb_state = QLabel("未连接")
        self.lb_state.setObjectName("bigState")
        sl.addWidget(self.lb_state)
        sl.addStretch(1)
        self.lb_stats = QLabel("")
        self.lb_stats.setStyleSheet(
            f"color:{theme.color('fg.muted')};font-family:Consolas,monospace")
        sl.addWidget(self.lb_stats)
        self.chk_audio = QCheckBox("播放声音")
        self.chk_audio.setChecked(True)
        sl.addWidget(self.chk_audio)
        statebar.body.addLayout(sl)
        left.addWidget(statebar)

        view_controls = QHBoxLayout()
        self.btn_live_view = QPushButton("直播")
        self.btn_live_view.setCheckable(True)
        self.btn_live_view.setChecked(True)
        self.btn_local_view = QPushButton("本机摄像头")
        self.btn_local_view.setCheckable(True)
        self.cb_local_camera = QComboBox()
        self.cb_local_camera.setMinimumWidth(180)
        self.cb_local_camera.setToolTip("选择这台电脑用于实时预览的摄像头")
        self.btn_refresh_camera = QPushButton("刷新设备")
        self.btn_refresh_camera.setObjectName("compact")
        self.btn_refresh_camera.clicked.connect(self._refresh_local_cameras)
        self.btn_camera_toggle = QPushButton("开启摄像头")
        self.btn_camera_toggle.setObjectName("primary")
        self.btn_camera_toggle.clicked.connect(self._toggle_local_camera)
        self.btn_fold_settings = QPushButton("收起设置")
        self.btn_fold_settings.setCheckable(True)
        self.btn_live_view.clicked.connect(lambda: self._set_view_mode(0))
        self.btn_local_view.clicked.connect(lambda: self._set_view_mode(1))
        view_controls.addWidget(self.btn_live_view)
        view_controls.addWidget(self.btn_local_view)
        view_controls.addWidget(self.cb_local_camera)
        view_controls.addWidget(self.btn_refresh_camera)
        view_controls.addWidget(self.btn_camera_toggle)
        view_controls.addStretch(1)
        view_controls.addWidget(self.btn_fold_settings)
        left.addLayout(view_controls)

        self.video = VideoWidget()
        self.local_video = VideoWidget()
        self.local_video.clear("未检测到摄像头")
        self.btn_video_fullscreen = QPushButton("全屏")
        self.btn_video_fullscreen.setObjectName("compact")
        self.btn_video_fullscreen.setToolTip("全屏显示当前视频，按 Esc 退出")
        self.btn_video_fullscreen.clicked.connect(
            lambda: self.video_stack.currentWidget().show_fullscreen())
        view_controls.addWidget(self.btn_video_fullscreen)
        self.video_stack = QStackedWidget()
        self.video_stack.addWidget(self.video)
        self.video_stack.addWidget(self.local_video)
        left.addWidget(self.video_stack, 1)
        outer.addLayout(left, 1)

        side = QWidget()
        self.side = side
        side.setMinimumWidth(240)
        side.setMaximumWidth(420)
        sv = QVBoxLayout(side)
        sv.setContentsMargins(0, 0, 0, 0)
        sv.setSpacing(12)

        g_conn = Card("连接")
        self.ed_cam = QLineEdit()
        self.ed_cam.setPlaceholderText("对方 CamCode，如 K7M2-9QXA")
        self.ed_cam.setFont(QFont("Consolas", 12))
        self.ed_cam.setMinimumHeight(30)
        g_conn.add(self.ed_cam)

        self.cb_proto = QComboBox()
        # RTSP 放第一位：实测 SRT(UDP) 在本机拉流只有 16fps 且丢包花屏，
        # RTSP/TCP 有反压不丢包、稳定 25-28fps。SRT 只在必须穿 UDP 时用。
        self.cb_proto.addItems(["RTSP（推荐·稳定）", "SRT（低延迟·加密）",
                                "HLS（最抗丢包）"])
        self.cb_preview = QComboBox()
        # 预览尺寸越小，解码与管道拷贝越省，卡顿越少；不影响录像与对方上传。
        self.cb_preview.addItems([
            "540p（流畅，推荐）",
            "720p（与原画一致）",
            "360p（最省）",
        ])
        self.cb_preview.setToolTip(
            "只影响你这边显示的清晰度，不影响云端流量，也不影响对方录像。\n"
            "画面卡顿时往下调一档。")
        rp = g_conn.row(QLabel("协议"), self.cb_proto)
        rp.setStretch(1, 1)
        rq = g_conn.row(QLabel("预览"), self.cb_preview)
        rq.setStretch(1, 1)

        self.btn_play = QPushButton("观看")
        self.btn_play.setObjectName("primary")
        self.btn_play.setMinimumHeight(34)
        self.btn_play.clicked.connect(self.start)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.setMinimumHeight(34)
        self.btn_stop.setEnabled(False)
        self.btn_stop.clicked.connect(self.stop_current)
        rb = g_conn.row(self.btn_play, self.btn_stop)
        rb.setStretch(0, 1)
        rb.setStretch(1, 1)
        sv.addWidget(g_conn)

        g_wake = Card("远程唤醒", "叫对方开播")
        self.dot_remote = g_wake.head_dot()
        self.btn_wake = QPushButton("请求对方开播")
        self.btn_wake.setMinimumHeight(32)
        self.btn_wake.setToolTip(
            "对方软件只需处于打开状态（摄像头不用开）。\n"
            "点击后云服务器会把命令投递给对方，它自己开始录制 + 推流，\n"
            "到达时长上限会自动停止。")
        self.btn_wake.clicked.connect(self.request_live)
        g_wake.add(self.btn_wake)
        self.sp_wake_min = NumericField(30, 1, 180, step=1, suffix=" 分钟")
        rw1 = g_wake.row(QLabel("开播时长"), self.sp_wake_min)
        rw1.setStretch(1, 1)
        self.stop_mode = QComboBox()
        self.stop_mode.addItems(["停止推流（继续录制）", "停止录制和推流"])
        self.stop_mode.setToolTip("选择远端需要停止的内容")
        g_wake.add(self.stop_mode)
        self.btn_wake_stop = QPushButton("请求停止")
        self.btn_wake_stop.setMinimumHeight(30)
        self.btn_wake_stop.clicked.connect(self.request_stop)
        g_wake.add(self.btn_wake_stop)
        self.lb_remote = QLabel("对方状态：未知")
        self.lb_remote.setObjectName("subtle")
        self.lb_remote.setWordWrap(True)
        g_wake.add(self.lb_remote)
        sv.addWidget(g_wake)
        self.btn_fold_settings.clicked.connect(self._toggle_settings)
        sv.addStretch(1)
        outer.addWidget(side)
        self._set_settings_folded(bool(self.app.cfg.extra.get("view_settings_folded", False)))

        # 对方状态轮询（只在用户点过唤醒后才开，省请求）
        self._remote_poll = QTimer(self)
        self._remote_poll.timeout.connect(self._refresh_remote_state)

    # ------------------------------------------------------------------ #
    def _set_view_mode(self, index: int, autoplay: bool = True) -> None:
        self.video_stack.setCurrentIndex(index)
        self.btn_live_view.setChecked(index == 0)
        self.btn_local_view.setChecked(index == 1)
        if index == 0:
            self.stop_local()
        elif self.player is not None:
            self.stop()
        if index == 1:
            self._refresh_local_cameras()

    def stop_current(self) -> None:
        if self.video_stack.currentIndex() == 1:
            self.stop_local()
        else:
            self.stop()

    def stop_local(self) -> None:
        capture, self._local_capture = self._local_capture, None
        if capture is not None:
            threading.Thread(target=capture.stop, daemon=True,
                             name="LocalCameraStop").start()
        self.btn_camera_toggle.setText("开启摄像头")
        self.btn_camera_toggle.setObjectName("primary")
        self.btn_camera_toggle.style().unpolish(self.btn_camera_toggle)
        self.btn_camera_toggle.style().polish(self.btn_camera_toggle)
        self.local_video.clear("本机摄像头已关闭")

    def _refresh_local_cameras(self) -> None:
        send_page = getattr(self.app, "send_page", None)
        if send_page is not None:
            send_page.scan_devices()
        QTimer.singleShot(1200, self._copy_local_camera_list)

    def _copy_local_camera_list(self) -> None:
        send_page = getattr(self.app, "send_page", None)
        source = getattr(send_page, "cb_video", None)
        values = [source.itemText(i) for i in range(source.count())] if source else []
        current = self.cb_local_camera.currentText()
        self.cb_local_camera.blockSignals(True)
        self.cb_local_camera.clear()
        self.cb_local_camera.addItems(values)
        if current and self.cb_local_camera.findText(current) >= 0:
            self.cb_local_camera.setCurrentText(current)
        self.cb_local_camera.blockSignals(False)
        if not values:
            self.local_video.clear("未检测到摄像头")

    def _toggle_local_camera(self) -> None:
        if self._local_capture is not None:
            self.stop_local()
            return
        self._set_view_mode(1)
        device = self.cb_local_camera.currentText().strip()
        if not device:
            self.local_video.clear("未检测到摄像头，请刷新设备")
            self._copy_local_camera_list()
            return
        capture = LocalCameraCapture(
            device,
            lambda arr, w, h: self.local_frame_signal.emit(0, arr, w, h),
            lambda text: self.local_state_signal.emit(0, text))
        self._local_capture = capture
        self.local_video.clear(f"正在打开摄像头：{device}")
        self.btn_camera_toggle.setText("关闭摄像头")
        self.btn_camera_toggle.setObjectName("danger")
        self.btn_camera_toggle.style().unpolish(self.btn_camera_toggle)
        self.btn_camera_toggle.style().polish(self.btn_camera_toggle)
        threading.Thread(target=capture.start, daemon=True,
                         name="LocalCameraStart").start()

    def _set_settings_folded(self, folded: bool) -> None:
        self.side.setVisible(not folded)
        self.btn_fold_settings.setChecked(folded)
        self.btn_fold_settings.setText("展开设置" if folded else "收起设置")
        self.app.cfg.extra["view_settings_folded"] = folded
        save_config(self.app.cfg)

    def _toggle_settings(self, folded: bool) -> None:
        self._set_settings_folded(folded)

    def _on_local_frame(self, generation: int, arr: np.ndarray,
                        w: int, h: int) -> None:
        if generation == self._local_generation:
            self.local_video.set_frame(arr, w, h)

    def _on_local_state(self, generation: int, message: str) -> None:
        if generation == self._local_generation and message:
            if "退出" in message or "失败" in message:
                self._local_capture = None
                self.btn_camera_toggle.setText("开启摄像头")
                self.local_video.clear(message)
            self.lb_state.setText(f"本机摄像头：{message}")
            col = theme.color("success.fg") if "正在" in message else theme.color("fg.muted")
            self.lb_state.setStyleSheet(f"color:{col}")

    def set_busy(self, busy: bool) -> None:
        self.btn_play.setEnabled(not busy)
        self.btn_stop.setEnabled(busy)

    def start(self) -> None:
        cred = self.app.cfg.cred()
        if cred is None:
            QMessageBox.warning(self, "缺少服务器密钥", "请先填写 ServerKey。")
            return
        code = self.ed_cam.text().strip()
        if not is_valid_camcode(code):
            QMessageBox.warning(self, "CamCode 无效",
                                "请输入发送端显示的 8 位 CamCode。")
            return
        proto = ["rtsp", "srt", "hls"][self.cb_proto.currentIndex()]
        url = build_stream_url(cred, code, proto)
        old_player = self.player
        self._player_generation += 1
        generation = self._player_generation
        self.player = None
        if old_player is not None:
            self._append_log("[ui] 已在播放，后台停止旧连接")

        self._append_log(f"[ui] 拉流 {proto.upper()} → {code}")
        pw, ph = {
            0: (960, 540),
            1: (1280, 720),
            2: (640, 360),
        }.get(self.cb_preview.currentIndex(), (960, 540))
        player = Player(
            on_frame=lambda a, w, h, gen=generation:
                self.frame_signal.emit(gen, a, w, h),
            on_state=lambda st, m, gen=generation:
                self.state_signal.emit(gen, st, m),
            on_log=lambda s, gen=generation:
                self.log_signal.emit(s) if gen == self._player_generation else None,
            on_stats=lambda st, gen=generation:
                self.stats_signal.emit(gen, st),
            max_width=pw,
            max_height=ph,
            audio=self.chk_audio.isChecked(),
        )
        self.player = player
        self.set_busy(True)
        self.video.clear("连接中…")
        threading.Thread(
            target=self._start_player_worker,
            args=(generation, old_player, player, url),
            daemon=True, name="PlayerStart").start()

    def _start_player_worker(self, generation: int,
                             old_player: Player | None,
                             player: Player, url: str) -> None:
        error = ""
        with self._player_lock:
            if old_player is not None:
                try:
                    old_player.stop()
                except Exception as exc:  # noqa: BLE001
                    self.log_signal.emit(f"[player] 旧连接停止失败：{exc}")
            if generation != self._player_generation:
                return
            try:
                player.start(url)
            except Exception as exc:  # noqa: BLE001
                error = f"{type(exc).__name__}: {exc}"
        self.player_start_done.emit(generation, error)

    def _on_player_start_done(self, generation: int, error: str) -> None:
        if generation != self._player_generation:
            return
        if error:
            self.player = None
            self.set_busy(False)
            self._apply_player_state(generation, "error", f"播放启动失败：{error}")
            self.video.clear("连接失败")

    def _on_frame(self, generation: int, arr: np.ndarray,
                  w: int, h: int) -> None:
        if generation != self._player_generation:
            return
        self.video.set_frame(arr, w, h)

    def _on_stats(self, generation: int, s: PlayerStats) -> None:
        if generation == self._player_generation:
            self.lb_stats.setText(f"{s.fps:5.1f} fps　{s.frames} 帧")

    def _on_state(self, generation: int, st: str, msg: str) -> None:
        if generation == self._player_generation:
            self.state_signal.emit(generation, st, msg)

    def _apply_player_state(self, generation: int, st: str, msg: str) -> None:
        if generation != self._player_generation:
            return
        key = {"playing": "success.fg", "connecting": "attention.fg",
               "reconnecting": "attention.fg",
               "error": "danger.fg"}.get(st, "fg.muted")
        col = theme.color(key)
        self.lb_state.setText(msg)
        self.lb_state.setStyleSheet(f"color:{col}")
        self.dot.setStyleSheet(f"font-size:15px;color:{col}")

    def _append_log(self, s: str) -> None:
        self.app.console.append("view", s)

    # ------------------------------------------------------------------ #
    # 远程唤醒（向云端投递 trigger/stop，由对方机器自己开播）
    # ------------------------------------------------------------------ #
    def request_live(self) -> None:
        cred = self.app.cfg.cred()
        if cred is None:
            QMessageBox.warning(self, "缺少服务器密钥", "请先填写 ServerKey。")
            return
        code = self.ed_cam.text().strip()
        if not is_valid_camcode(code):
            QMessageBox.warning(self, "CamCode 无效",
                                "请输入对方显示的 8 位 CamCode。")
            return
        minutes = self.sp_wake_min.value()
        self.btn_wake.setEnabled(False)
        self.lb_remote.setText("对方状态：正在投递命令…")
        self._append_log(f"[remote] 请求 {code} 开播 {minutes} 分钟")

        def work():
            r = ControlClient(cred).trigger(code, minutes, push=True)
            self.remote_result.emit(r, code, minutes)
        threading.Thread(target=work, daemon=True).start()

    def request_stop(self) -> None:
        cred = self.app.cfg.cred()
        code = self.ed_cam.text().strip()
        if cred is None or not is_valid_camcode(code):
            return
        stop_record = self.stop_mode.currentIndex() == 1
        stop_push = True
        self._append_log(f"[remote] 请求 {code} {'停止录制和推流' if stop_record else '停止推流（继续录制）'}")
        threading.Thread(
            target=lambda: ControlClient(cred).stop_remote(
                code, stop_record=stop_record, stop_push=stop_push),
            daemon=True).start()
        QTimer.singleShot(1200, self._refresh_remote_state)

    def _on_wake_result(self, ok, code: str, minutes: int) -> None:
        self.btn_wake.setEnabled(True)
        if ok:
            self.lb_remote.setText("对方状态：命令已投递，等待对方开播…")
            col = theme.color("attention.fg")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            self._append_log("[remote] 命令已送达云端（对方会自己开摄像头）")
            self._remote_poll.start(3000)
            QTimer.singleShot(6000, self._refresh_remote_state)
        else:
            self.lb_remote.setText("对方状态：云端控制服务不可达")
            col = theme.color("danger.fg")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            self._append_log("[remote] 投递失败 —— 检查 8443 端口与网络")

    def _refresh_remote_state(self) -> None:
        cred = self.app.cfg.cred()
        code = self.ed_cam.text().strip()
        if cred is None or not is_valid_camcode(code):
            self._remote_poll.stop()
            return

        def work():
            st = ControlClient(cred).state(code)
            self.remote_state.emit(st)
        threading.Thread(target=work, daemon=True).start()

    def _apply_remote_state(self, st) -> None:
        if st is None:
            self.lb_remote.setText("对方状态：云端不可达")
            col = theme.color("danger.fg")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            return
        text = st.describe() if isinstance(st, ControlState) else str(st)
        self.lb_remote.setText(f"对方状态：{text}")
        live = isinstance(st, ControlState) and st.is_live
        if live:
            col = theme.color("success.fg")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            # 对方已经在推流了 —— 直接开始播放，别让用户再找按钮
            if self.player is None and not self._auto_played:
                self._auto_played = True
                self._append_log("[remote] 对方已开播 —— 自动开始播放")
                QTimer.singleShot(1500, self._auto_play)
        else:
            col = theme.color("fg.muted")
            self.lb_remote.setStyleSheet(f"color:{col}")
            self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")
            # 云端说对方已经不在播了，但我们还在拉流重连 —— 立刻收手。
            # 否则就是对着一条不存在的流无限 404，日志刷屏、白烧 CPU。
            if self.player is not None:
                self._append_log("[remote] 对方已停止直播 —— 结束本地播放")
                self.stop()
            self._auto_played = False           # 对方已停，下次还能自动播

    def refresh_colors(self) -> None:
        self.lb_stats.setStyleSheet(
            f"color:{theme.color('fg.muted')};font-family:Consolas,monospace")
        if self.player is None:
            self._apply_player_state(self._player_generation,
                                     "idle", self.lb_state.text() or "未连接")
        col = theme.color("fg.subtle")
        self.lb_remote.setStyleSheet(f"color:{col}")
        self.dot_remote.setStyleSheet(f"font-size:12px;color:{col}")

    def _auto_play(self) -> None:
        if self.player is not None:
            return
        self.start()

    def stop(self) -> None:
        if self._remote_poll.isActive():
            self._remote_poll.stop()
        old_player = self.player
        self._player_generation += 1
        self.player = None
        if old_player is not None:
            threading.Thread(
                target=self._stop_player_worker,
                args=(old_player,), daemon=True,
                name="PlayerStop").start()
        self.video.clear("未连接")
        self._apply_player_state(self._player_generation, "idle", "未连接")
        self.set_busy(False)
        self._append_log("[ui] 已停止，后台回收播放器")

    def _stop_player_worker(self, player: Player) -> None:
        with self._player_lock:
            try:
                player.stop()
            except Exception as exc:  # noqa: BLE001
                self.log_signal.emit(f"[player] 停止失败：{exc}")


# --------------------------------------------------------------------------- #
# 录像回放页
# --------------------------------------------------------------------------- #
class LibraryPage(QWidget):
    # Player 回调在后台线程，同样只能用信号回主线程。
    frame_signal = pyqtSignal(int, object, int, int)
    info_signal = pyqtSignal(int, str)
    playback_started = pyqtSignal(int, str)

    def __init__(self, app: "MainWindow"):
        super().__init__()
        self.app = app
        self.player: Player | None = None
        self._player_generation = 0
        self._player_lock = threading.Lock()
        self._build()
        self.frame_signal.connect(self._on_frame)
        self.info_signal.connect(self._on_info)
        self.playback_started.connect(self._on_playback_started)

    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(20, 16, 20, 14)
        outer.setSpacing(12)

        top = Card()
        tl = QHBoxLayout()
        tl.setSpacing(9)
        self.ed_dir = QLineEdit()
        self.ed_dir.setReadOnly(True)
        tl.addWidget(self.ed_dir, 1)
        btn = QPushButton("刷新")
        btn.clicked.connect(self.refresh)
        tl.addWidget(btn)
        btn_open = QPushButton("打开目录")
        btn_open.clicked.connect(self._open_folder)
        tl.addWidget(btn_open)
        top.body.addLayout(tl)
        outer.addWidget(top)

        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        split.setHandleWidth(10)

        left = QWidget()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(0, 0, 0, 0)
        ll.setSpacing(8)
        cap = QLabel("录像文件（双击播放）")
        cap.setObjectName("cardTitle")
        ll.addWidget(cap)
        self.list = QListWidget()
        self.list.itemDoubleClicked.connect(lambda _: self.play_selected())
        ll.addWidget(self.list, 1)
        split.addWidget(left)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(8)
        self.video = VideoWidget()
        rl.addWidget(self.video, 1)
        ctrl = QHBoxLayout()
        ctrl.setSpacing(8)
        self.btn_play = QPushButton("播放选中")
        self.btn_play.setObjectName("primary")
        self.btn_play.clicked.connect(self.play_selected)
        ctrl.addWidget(self.btn_play)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.clicked.connect(self.stop)
        ctrl.addWidget(self.btn_stop)
        self.btn_fullscreen = QPushButton("全屏")
        self.btn_fullscreen.setObjectName("compact")
        self.btn_fullscreen.setToolTip("全屏显示回放，按 Esc 退出")
        self.btn_fullscreen.clicked.connect(self.video.show_fullscreen)
        ctrl.addWidget(self.btn_fullscreen)
        self.lb_info = QLabel("")
        self.lb_info.setObjectName("subtle")
        ctrl.addWidget(self.lb_info, 1)
        rl.addLayout(ctrl)
        split.addWidget(right)
        split.setSizes([356, 744])
        outer.addWidget(split, 1)

    def set_dir(self, d: str) -> None:
        self.ed_dir.setText(d)
        self.refresh()

    def refresh(self) -> None:
        d = self.ed_dir.text().strip()
        self.list.clear()
        if not d or not Path(d).is_dir():
            self.lb_info.setText("目录不存在")
            return
        st = Storage(d)
        segs = [s for s in st.scan() if Path(s.path).suffix.lower() == ".mp4"]
        for s in segs:
            mb = s.size / 1048576
            dur = s.duration or probe_duration(Path(s.path))
            # 名字去掉 cam_ 前缀、字节数不补空格，否则 356px 列宽会把时长挤掉
            short = s.name[4:] if s.name.startswith("cam_") else s.name
            item = QListWidgetItem(f"{short}   {mb:.1f} MB · {dur:.1f}s")
            item.setData(Qt.UserRole, s.path)
            item.setToolTip(s.path)
            self.list.addItem(item)
        self.lb_info.setText(f"{len(segs)} 个文件，共 {st.total_size_gb():.2f} GB")

    def _open_folder(self) -> None:
        d = self.ed_dir.text().strip()
        if d and Path(d).is_dir():
            os.startfile(d)  # noqa: S606

    def play_selected(self) -> None:
        item = self.list.currentItem()
        if not item:
            return
        path = item.data(Qt.UserRole)
        old_player = self.player
        self._player_generation += 1
        generation = self._player_generation
        self.player = None
        self.lb_info.setText(f"播放 {Path(path).name}")
        player = Player(
            on_frame=lambda a, w, h, gen=generation:
                self.frame_signal.emit(gen, a, w, h),
            on_state=lambda st, m, gen=generation:
                self.info_signal.emit(gen, m),
            max_width=1280, max_height=720, audio=True, jitter=False,
            auto_reconnect=False)
        self.player = player
        threading.Thread(
            target=self._start_playback_worker,
            args=(generation, old_player, player, path),
            daemon=True, name="PlaybackStart").start()

    def _start_playback_worker(self, generation: int,
                               old_player: Player | None,
                               player: Player, path: str) -> None:
        error = ""
        with self._player_lock:
            if old_player is not None:
                try:
                    old_player.stop()
                except Exception as exc:  # noqa: BLE001
                    error = f"停止旧回放失败：{exc}"
            if generation == self._player_generation and not error:
                try:
                    player.start(path)
                except Exception as exc:  # noqa: BLE001
                    error = f"{type(exc).__name__}: {exc}"
        if error:
            self.playback_started.emit(generation, error)

    def _on_frame(self, generation: int, arr: np.ndarray,
                  w: int, h: int) -> None:
        if generation == self._player_generation:
            self.video.set_frame(arr, w, h)

    def _on_info(self, generation: int, text: str) -> None:
        if generation == self._player_generation:
            self.lb_info.setText(text)

    def _on_playback_started(self, generation: int, error: str) -> None:
        if generation != self._player_generation or not error:
            return
        self.player = None
        self.lb_info.setText(error)
        self.video.clear("播放失败")

    def stop(self) -> None:
        old_player = self.player
        self._player_generation += 1
        self.player = None
        if old_player is not None:
            threading.Thread(
                target=self._stop_playback_worker,
                args=(old_player,), daemon=True,
                name="PlaybackStop").start()
        self.video.clear("未播放")

    def _stop_playback_worker(self, player: Player) -> None:
        with self._player_lock:
            try:
                player.stop()
            except Exception as exc:  # noqa: BLE001
                self.info_signal.emit(self._player_generation,
                                      f"停止回放失败：{exc}")



# --------------------------------------------------------------------------- #
# 主窗口
# --------------------------------------------------------------------------- #
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.cfg: AppConfig = load_config()
        # 定时规则单独存一个 JSON（不含密码，可随手备份/抄给别的机器）
        self.schedule_path = config_dir() / "schedule.json"
        self.schedule: ScheduleConfig = load_schedule(self.schedule_path)
        self._scheduler: Scheduler | None = None
        self.setWindowTitle(f"{APP_NAME} v{__version__}")
        # 尺寸按屏幕可用区域收口。别的机器可能是 1366x768、或者开了
        # 150% 缩放（逻辑分辨率只剩 1280x640），1080x800 会超出屏幕；
        # 一超出 Qt 就把内容按最小尺寸压扁，卡片只剩一条标题。
        try:
            scr = QApplication.primaryScreen().availableGeometry()
            self.resize(min(1180, max(720, scr.width() - 60)),
                        min(860, max(560, scr.height() - 80)))
        except Exception:
            self.resize(1080, 800)
        self._build()
        self._start_scheduler()

    def showEvent(self, ev) -> None:
        super().showEvent(ev)
        theme.apply_titlebar(self)

    def _start_scheduler(self) -> None:
        self._scheduler = Scheduler(
            self.schedule,
            on_change=self._on_schedule_change,
            interval_s=20.0,
        )
        self._scheduler.start()

    def _on_schedule_change(self, rec: bool, push: bool, desc: str) -> None:
        """Scheduler 在后台线程回调，必须切回 UI 线程。"""
        QTimer.singleShot(
            0, lambda: self.send_page.on_schedule_change(rec, push, desc))

    def _build(self) -> None:
        central = QWidget()
        central.setObjectName("root")
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # ---------------- 顶栏 ----------------
        header = QFrame()
        header.setObjectName("header")
        hl = QHBoxLayout(header)
        hl.setContentsMargins(18, 10, 12, 10)
        hl.setSpacing(10)
        brand = QLabel("CamRelay")
        brand.setObjectName("brand")
        hl.addWidget(brand)
        ver = QLabel(f"v{__version__}")
        ver.setObjectName("subtle")
        hl.addWidget(ver)
        hl.addSpacing(12)
        self.lb_server = QLabel("未配置服务器")
        hl.addWidget(self.lb_server)
        hl.addStretch(1)
        btn_key = QPushButton("服务器密钥…")
        btn_key.clicked.connect(self.edit_server_key)
        hl.addWidget(btn_key)
        self.btn_theme = QPushButton("")
        self.btn_theme.setFixedWidth(38)
        self.btn_theme.clicked.connect(self.toggle_theme)
        hl.addWidget(self.btn_theme)
        root.addWidget(header)

        # ---------------- 侧栏 + 页面栈 ----------------
        body = QHBoxLayout()
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)

        sidebar = QFrame()
        sidebar.setObjectName("sidebar")
        sidebar.setMinimumWidth(160)
        sidebar.setMaximumWidth(280)
        sl = QVBoxLayout(sidebar)
        sl.setContentsMargins(10, 14, 10, 12)
        sl.setSpacing(3)

        self.nav_group = QButtonGroup(self)
        self.nav_group.setExclusive(True)
        self._navs: list[QPushButton] = []
        for idx, txt in enumerate(("录制 · 直播", "观看 · 回放",
                                   "定时规则", "录像文件", "聊天室")):
            b = QPushButton(f"    {txt}")
            b.setObjectName("nav")
            b.setIcon(theme.nav_icon(idx))
            b.setIconSize(QSize(16, 16))
            b.setCheckable(True)
            b.setMinimumHeight(34)
            b.setCursor(Qt.PointingHandCursor)
            self.nav_group.addButton(b, idx)
            sl.addWidget(b)
            self._navs.append(b)
        self.nav_group.buttonClicked.connect(
            lambda b: self._set_page(self.nav_group.id(b)))
        sl.addStretch(1)
        # 用词按用户约定：这个勾选框叫「最小化到系统栏」；
        # 勾上后「点右上角叉」= 收进通知区域（最小化到托盘），
        # 而「点最小化按钮」始终只是缩到任务栏，两者别混。
        self.chk_tray = QCheckBox("最小化到系统栏")
        self.chk_tray.setToolTip(
            "勾选后点右上角的 × 会把窗口收进任务栏通知区域（最小化到托盘），"
            "录制与推流继续运行；点最小化按钮则始终只是缩到任务栏；"
            "要真正退出程序请用托盘图标的「退出」")
        sl.addWidget(self.chk_tray)
        sl.addSpacing(6)
        self.lb_side = QLabel("")
        self.lb_side.setObjectName("subtle")
        self.lb_side.setWordWrap(True)
        sl.addWidget(self.lb_side)
        body.addWidget(sidebar)

        center = QVBoxLayout()
        center.setContentsMargins(0, 0, 0, 0)
        center.setSpacing(0)
        self.send_page = SendPage(self)
        self.view_page = ViewPage(self)
        self.schedule_page = SchedulePage(self)
        self.lib_page = LibraryPage(self)
        self.room_page = RoomView(self)
        self.stack = QStackedWidget()
        self.stack.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        # 录制页和定时页内容多、行高固定，窗口矮的时候不能让它压缩，
        # 套一层滚动区：宁可出滚动条，也不要把卡片压成一条标题。
        # 观看页和录像页主体是视频，本身能伸缩，不加滚动区。
        for w in (self.send_page, self.view_page,
                  self.schedule_page, self.lib_page, self.room_page):
            self.stack.addWidget(self._scroll_host(w)
                                 if w in (self.send_page, self.schedule_page)
                                 else w)
        center.addWidget(self.stack, 1)
        self.console = Console()
        center.addWidget(self.console)
        body.addLayout(center, 1)
        root.addLayout(body, 1)

        # 定时规则被改动后立刻重新判定一次，不用等 20 秒轮询
        self.schedule_page.changed.connect(self._on_schedule_edited)

        self._set_page(0)
        self._refresh_server_label()
        self._refresh_theme_button()
        theme.apply_titlebar(self)
        self._init_tray()

        self._clock = QTimer(self)
        self._clock.timeout.connect(self._tick)
        self._clock.start(1000)

        # 把上次的配置回填到控件（UI 重写时漏掉过一次，别删）
        self._apply_config_to_ui()

    # ------------------------------------------------------------------ #
    @staticmethod
    def _scroll_host(w: QWidget) -> QScrollArea:
        """把页面套进无边框滚动区，内容不会被压扁，矮屏幕只出滚动条。"""
        sa = QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QFrame.NoFrame)
        sa.setHorizontalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sa.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        sa.viewport().setAutoFillBackground(False)
        sa.setWidget(w)
        return sa

    def _set_page(self, idx: int) -> None:
        idx = max(0, min(idx, self.stack.count() - 1))
        old_idx = self.stack.currentIndex()
        if old_idx == 4 and idx != 4:
            # 切页不是退房：只暂停播放器，保留房间身份与心跳
            self.room_page.suspend()
        self.stack.setCurrentIndex(idx)
        for i, b in enumerate(self._navs):
            b.setChecked(i == idx)
            b.setIcon(theme.nav_icon(
                i, "fg.default" if i == idx else "fg.muted"))
        names = ["录制 · 直播", "观看 · 回放", "定时规则", "录像文件", "聊天室"]
        self.console.lb_title.setText(f"运行日志 · {names[idx]}")
        if idx == 3:
            self.lib_page.set_dir(self.send_page.ed_dir.text()
                                  or self.cfg.record_dir)

    # ---------------------------- 托盘 ---------------------------- #
    def _init_tray(self) -> None:
        """系统托盘：关闭窗口不退出，录制继续跑。"""
        self.tray: QSystemTrayIcon | None = None
        self._quitting = False
        self._tray_tip_shown = False
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.chk_tray.setEnabled(False)
            self.chk_tray.setChecked(False)
            self.chk_tray.setText("最小化到系统栏（本机不可用）")
            self.chk_tray.setToolTip(
                "这台机器的通知区域不可用（或被系统策略禁用、被任务栏设置隐藏），"
                "所以这个选项暂时用不了。关闭窗口将直接退出程序。")
            return
        icon = QApplication.windowIcon()
        if icon.isNull():
            try:
                from . import appicon
                icon = appicon.icon()
            except Exception:
                icon = self.style().standardIcon(self.style().SP_ComputerIcon)
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip(f"{APP_NAME} v{__version__}")
        menu = QMenu(self)
        act_show = QAction("打开主窗口", self)
        act_show.triggered.connect(self._show_from_tray)
        act_start = QAction("开始录制", self)
        act_start.triggered.connect(self._tray_start)
        act_stop = QAction("停止录制", self)
        act_stop.triggered.connect(self._tray_stop)
        act_quit = QAction("退出", self)
        act_quit.triggered.connect(self._quit_app)
        for a in (act_show, act_start, act_stop):
            menu.addAction(a)
        menu.addSeparator()
        menu.addAction(act_quit)
        tray.setContextMenu(menu)
        tray.activated.connect(self._tray_activated)
        tray.show()
        self.tray = tray

    def _tray_activated(self, reason) -> None:
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self._show_from_tray()

    def _show_from_tray(self) -> None:
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def _tray_start(self) -> None:
        self._show_from_tray()
        self._set_page(0)
        self.send_page.start(auto=False)

    def _tray_stop(self) -> None:
        try:
            self.send_page.stop()
        except Exception:
            pass

    def _hide_to_tray(self) -> None:
        self.hide()
        if self.tray is not None and not self._tray_tip_shown:
            self._tray_tip_shown = True
            self.tray.showMessage(
                APP_NAME, "已最小化到托盘，录制与远程唤醒继续运行。\n"
                "右键托盘图标可以停止录制或退出。",
                QSystemTrayIcon.Information, 4000)

    def _quit_app(self) -> None:
        self._quitting = True
        self.close()
        QApplication.quit()

    def changeEvent(self, ev) -> None:
        # 注意：以前这里"一最小化就收进托盘"，导致点最小化按钮直接消失在任务栏，
        # 跟用户预期不符。现在的分工是：
        #   点最小化  -> 正常缩到任务栏（本方法不拦）
        #   点关闭    -> 按设置收进通知区域（见 closeEvent）
        super().changeEvent(ev)

    def _refresh_theme_button(self) -> None:
        dark = theme.current() == "dark"
        self.btn_theme.setText("")
        self.btn_theme.setIcon(theme.theme_icon("sun" if dark else "moon"))
        self.btn_theme.setIconSize(QSize(16, 16))
        self.btn_theme.setToolTip(
            "切换到亮色主题" if dark else "切换到暗色主题")

    def toggle_theme(self) -> None:
        target = "light" if theme.current() == "dark" else "dark"
        theme.apply_theme(QApplication.instance(), target)
        self.cfg.extra["theme"] = target
        try:
            save_config(self.cfg)
        except OSError:
            pass
        self._refresh_theme_button()
        self._refresh_server_label()
        self.send_page.refresh_colors()
        self.view_page.refresh_colors()
        self.schedule_page.refresh_colors()
        self.room_page.refresh_colors()
        theme.apply_titlebar(self)

    def _on_schedule_edited(self) -> None:
        """规则改了：同步到调度器并立即重判。"""
        if self._scheduler:
            self._scheduler.config = self.schedule
            self._scheduler.poke()
        if self.send_page.storage:
            self.send_page.storage.min_free_gb = self.schedule.min_free_gb

    def _apply_config_to_ui(self) -> None:
        cfg = self.cfg
        sp = self.send_page
        if not sp.ed_dir.text():
            sp.ed_dir.setText(cfg.record_dir)
        if cfg.camcode:
            sp.ed_cam.setText(cfg.camcode)
            self.view_page.ed_cam.setText(cfg.camcode)
        sp.sp_crf.setValue(cfg.record_crf)
        sp.sp_seg.setValue(max(1, cfg.record_segment_minutes))
        # 上传码率档位：把保存的 kbps 映射回下拉索引
        _bt = [600, 800, 900, 1200, 1500]
        try:
            sp.cb_bitrate.setCurrentIndex(_bt.index(int(cfg.push_bitrate_k)))
        except ValueError:
            sp.cb_bitrate.setCurrentIndex(2)
        sp._update_traffic_label()
        # 远程唤醒开关与上限（记住上次选择）
        sp.chk_remote.setChecked(bool(cfg.remote_wake))
        sp.sp_live_limit.setValue(max(1, int(cfg.live_limit_min or 30)))
        sp.chk_live_limit.setChecked(bool(cfg.live_auto_stop))
        self.lib_page.set_dir(cfg.record_dir)
        if not sp.ed_dir.text().strip():
            sp.ed_dir.setText(str(Path.home() / "CamRelay" / "recordings"))
        sp._update_disk()
        try:
            self.chk_tray.setChecked(bool(cfg.tray_minimize))
        except Exception:
            pass
        # 启动就把设备列表填好，别让用户看到两个空下拉框。
        # 放到事件循环启动后执行，避免 ffmpeg -list_devices 拖慢窗口显示。
        QTimer.singleShot(120, sp.scan_devices)
        # 有完整配置就立刻开始听远程命令（摄像头不用开）
        QTimer.singleShot(400, sp.start_remote_watch)

    def _refresh_server_label(self) -> None:
        c = self.cfg.cred()
        base = (f"background:{theme.color('canvas.subtle')};"
                f"border:1px solid {theme.color('border.default')};"
                f"border-radius:10px;padding:2px 10px;font-size:12px")
        if c:
            lock = "√ 加密" if c.srt_pub_pass else "! 无口令"
            self.lb_server.setText(f"{c.host}:{c.srt_port}（SRT）　{lock}")
            self.lb_server.setStyleSheet(
                f"color:{theme.color('success.fg')};{base}")
            self.lb_side.setText(f"云端\n{c.host}")
        else:
            self.lb_server.setText(
                "未配置服务器 —— 点右侧按钮粘贴 ServerKey")
            self.lb_server.setStyleSheet(
                f"color:{theme.color('attention.fg')};{base}")

    def edit_server_key(self) -> None:
        dlg = ServerKeyDialog(self, self.cfg.cred())
        if dlg.exec_() != QDialog.Accepted:
            return
        text = dlg.value()
        try:
            decode_server_key(text)
        except ValueError as exc:
            QMessageBox.critical(self, "密钥无效", str(exc))
            return
        self.cfg.server_key = text
        save_config(self.cfg)
        self._refresh_server_label()
        self.console.append("app", "服务器密钥已保存（本机加密）")

    def _tick(self) -> None:
        # 定期把 CamCode/参数落盘，避免用户忘了设置
        cfg = self.cfg
        changed = False
        code = self.send_page.ed_cam.text().strip()
        if code and code != cfg.camcode:
            cfg.camcode = code
            changed = True
        d = self.send_page.ed_dir.text().strip()
        if d and d != cfg.record_dir:
            cfg.record_dir = d
            changed = True
        crf = self.send_page.sp_crf.value()
        if crf != cfg.record_crf:
            cfg.record_crf = crf
            changed = True
        seg = self.send_page.sp_seg.value()
        if seg != cfg.record_segment_minutes:
            cfg.record_segment_minutes = seg
            changed = True
        rw = self.send_page.chk_remote.isChecked()
        if rw != cfg.remote_wake:
            cfg.remote_wake = rw
            changed = True
        lim = self.send_page.sp_live_limit.value()
        if lim != cfg.live_limit_min:
            cfg.live_limit_min = lim
            changed = True
        las = self.send_page.chk_live_limit.isChecked()
        if las != cfg.live_auto_stop:
            cfg.live_auto_stop = las
            changed = True
        bk = self.send_page._bitrate_kbps()
        if bk != cfg.push_bitrate_k:
            cfg.push_bitrate_k = bk
            changed = True
        tm = self.chk_tray.isChecked()
        if tm != cfg.tray_minimize:
            cfg.tray_minimize = tm
            changed = True
        if changed:
            try:
                save_config(cfg)
            except OSError:
                pass

    def closeEvent(self, ev):
        # 勾了「最小化到托盘」时，关闭按钮只是藏起来：录制 / 推流 / 远程
        # 唤醒照常跑；真要退出走托盘菜单的「退出」。
        if (not self._quitting and self.cfg.tray_minimize
                and self.tray is not None):
            ev.ignore()
            self._hide_to_tray()
            return
        # 先把窗口收掉再收尾：ffmpeg 正常退出要 3 秒左右（两路编码要
        # flush），窗口干等着会像卡死。视觉上立刻消失，收尾在背后做完。
        self.hide()
        QApplication.processEvents()
        self._cleanup_all()
        super().closeEvent(ev)
        # setQuitOnLastWindowClosed(False) 之后必须自己收尾
        QTimer.singleShot(0, QApplication.quit)

    def _cleanup_all(self) -> None:
        """退出收尾：停线程、停进程，最后再兜一次底把摄像头放开。"""
        if self._scheduler:
            self._scheduler.stop()
        try:
            self.send_page.stop_remote_watch("")
        except Exception:
            pass
        try:
            self.view_page.stop_local()
        except Exception:
            pass
        for page in (self.send_page, self.view_page, self.lib_page, self.room_page):
            try:
                page.stop()
            except Exception:
                pass
        # 上面 stop() 若有 ffmpeg 赖着不走（wait 超时），设备会被孤儿进程
        # 攥住：下次启动就是 Could not run graph。这里只清本程序自己拉起的
        # ffmpeg，别人的一律不碰。
        try:
            killed = camwho.kill_our_ffmpeg()
            if killed:
                self.console.append("app", f"已清理残留 ffmpeg：{killed}")
        except Exception:
            pass
        try:
            save_config(self.cfg)
        except OSError:
            pass
        try:
            if self.tray is not None:
                self.tray.hide()
        except Exception:
            pass
