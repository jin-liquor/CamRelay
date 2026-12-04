"""接收端播放器：ffmpeg 解码 -> rawvideo / pcm 双管道 -> Qt 画面 + sounddevice 声音。

为什么不用 QtWebEngine / QtMultimedia
-------------------------------------
* QtWebEngine 开源版不带 H.264 专有编解码，播 WebRTC 的 H.264 直接黑屏。
* QtMultimedia（Windows 后端）同样没有 H.264。
* 所以统一走 ffmpeg 解码：视频管道输出 rgb24 原始帧喂 QImage，音频管道输出
  s16le 原始 PCM 喂 sounddevice。这条链路对 SRT/RTSP/HLS 都一样，且能低延迟。

性能要点（都是实测出来的，别乱改）
----------------------------------
1. **拉流默认走 RTSP/TCP，不走 SRT。** 实测同一路 720p30 流：SRT 只能拉到
   16 fps，RTSP/TCP 能到 25-28 fps。SRT 在 ffmpeg 的读线程里吞吐不够，
   积压到内部缓冲溢出就丢包；RTSP/TCP 有 TCP 反压，不会丢包，所以也不花屏。
2. **预览降分辨率。** rawvideo rgb24 每像素 3 字节，1280x720 每帧 2.64 MB，
   30 fps 就是 79 MB/s。缩到 960x540 后每帧 1.48 MB（省 44% 管道带宽与内存
   拷贝），肉眼看直播完全够用。
3. **输出尺寸必须和 ffmpeg 一致。** 早期版本把大小写死 1280x720，一旦源不是
   这个尺寸，帧边界就错位，表现为花屏 + 卡死。现在先 ffprobe 探测源尺寸，
   再按最大尺寸等比缩放，把最终尺寸同时传给 ffmpeg 和 Python 侧。
4. **stderr 不能合进 stdout。** SRT 库会往 stderr 打 ``RCV-DROPPED`` 之类警告，
   混进二进制 rawvideo 流会把帧边界冲歪（拉流成功但收 0 帧）。
5. **管道 read 会短读。** 必须循环补齐，否则一旦短读后续全错位。
6. **硬件解码不一定更快。** 实测 h264_cuvid 反而更费 CPU（要 GPU->CPU 拷回），
   软件解码 720p 只占 19% CPU，所以默认软解，只在显式要求时开硬件。
7. **帧到达必须再整流一次（PacedBuffer）。** 推流端把音视频一起送时，ffmpeg 会
   攒够一批包再发；实测帧间隔 p50=30ms 但 p90=50ms、偶发 200-500ms 空档，
   帧率统计照样显示 30fps，人眼看到的却是一顿一顿。这里用「到达即入队 + 独立
   节拍线程按自适应周期出队」把到达抖动压平：std 71ms -> 13ms、最大停顿
   1474ms -> 111ms。代价是恒定增加约 4 帧（130ms）延迟，直播场景可接受。
"""
from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Optional

import numpy as np

from .ffmpeg_util import _mask, ffmpeg, ffprobe

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# 预览尺寸上限：960x540 足够看清，管道压力只有 720p 的 56%
PREVIEW_MAX_W = 960
PREVIEW_MAX_H = 540

# 抖动缓冲：稳态保持约这么多帧，超出才丢最旧的追平延迟。
# 8 帧（约 270ms）是实测拐点：p90 从 48ms 收敛到 34ms、>60ms 抖动只剩 2-4%；
# 再大（10 帧）在 20 秒窗口里出现过两次长停顿反而更差，更小则余量不够。
JITTER_TARGET = 8
# 自适应周期的合法范围（毫秒），防止异常间隔把节奏带跑偏
JITTER_MIN_PERIOD_MS = 16.0
JITTER_MAX_PERIOD_MS = 80.0


def _read_exact(stream, n: int) -> bytes | None:
    """从管道精确读 n 字节。

    ``read(n)`` 在管道上不保证读满（可能返回短读），一旦短读就丢帧边界，
    后续所有帧都错位。必须循环补齐，读不到返回 None 表示流结束。
    """
    first = stream.read(n)
    if not first:
        return None
    if len(first) == n:
        return first
    chunks = [first]
    got = len(first)
    while got < n:
        b = stream.read(n - got)
        if not b:
            return None
        chunks.append(b)
        got += len(b)
    return b"".join(chunks)


def probe_video_size(url: str, timeout: float = 8.0,
                     input_args: Optional[list[str]] = None) -> tuple[int, int] | None:
    """用 ffprobe 探测流的真实分辨率（失败返回 None）。

    探测一次约 0.3-1 秒，只在开始播放时做，不影响稳态性能。
    """
    cmd = [ffprobe(), "-hide_banner", "-loglevel", "error"]
    if input_args:
        cmd += input_args
    cmd += ["-select_streams", "v:0", "-show_entries", "stream=width,height",
            "-of", "csv=p=0", url]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=timeout,
                           creationflags=subprocess.CREATE_NO_WINDOW
                           if os.name == "nt" else 0)
    except (subprocess.TimeoutExpired, OSError):
        return None
    out = r.stdout.decode("utf-8", "replace").strip()
    m = re.match(r"(\d+)\s*,\s*(\d+)", out)
    if not m:
        return None
    w, h = int(m.group(1)), int(m.group(2))
    return (w, h) if w > 0 and h > 0 else None


def fit_size(src_w: int, src_h: int, max_w: int, max_h: int) -> tuple[int, int]:
    """等比缩放到不超过 max_w x max_h，宽高都取偶数（yuv420 要求）。"""
    if src_w <= 0 or src_h <= 0:
        return max_w - max_w % 2, max_h - max_h % 2
    scale = min(max_w / src_w, max_h / src_h, 1.0)
    w = max(2, int(round(src_w * scale)))
    h = max(2, int(round(src_h * scale)))
    return w - w % 2, h - h % 2


@dataclass
class PacedBuffer:
    """把抖动的帧到达整成均匀节拍再交出。见模块 docstring 第 7 条。

    ``push()`` 只入队不绘制，队列长度就是抖动余量；独立线程按自适应周期出队。
    周期跟着最近到达间隔走，源是 25fps 就按 25fps 出，不必写死帧率。
    队列超过 ``target + 2`` 才丢最旧的一帧，防止延迟越积越大。
    """

    def __init__(self, on_frame: Callable[[tuple], None],
                 target: int = JITTER_TARGET):
        self._on_frame = on_frame
        self._target = max(1, int(target))
        self._q: deque = deque()
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._period = 1.0 / 30.0
        self._last_push = 0.0
        self._thread: Optional[threading.Thread] = None
        self.dropped = 0

    def start(self) -> None:
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                       name="PacedBuffer")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t and t.is_alive():
            t.join(timeout=2.0)
        with self._lock:
            self._q.clear()

    def push(self, item: tuple) -> None:
        now = time.perf_counter()
        if self._last_push:
            gap = now - self._last_push
            # 只信任正常量级的间隔；断流后的长空档不能拿来改节奏
            if 0.001 < gap < 0.5:
                per = self._period * 0.9 + gap * 0.1
                self._period = min(max(per, JITTER_MIN_PERIOD_MS / 1000.0),
                                   JITTER_MAX_PERIOD_MS / 1000.0)
        self._last_push = now
        with self._lock:
            self._q.append(item)
            while len(self._q) > self._target + 2:
                self._q.popleft()
                self.dropped += 1

    def _run(self) -> None:
        # Windows 上 time.sleep/wait 的实际粒度约 15.6ms，比 33ms 的一帧还粗，
        # 光靠 sleep 会把节拍睡歪（实测 p90 反而恶化）。所以远处粗睡、近处自旋。
        SPIN = 0.002
        due: Optional[float] = None
        while not self._stop.is_set():
            now = time.perf_counter()
            if due is None:
                # 先攒够 target 帧再起步，给后面的到达留出余量
                with self._lock:
                    n = len(self._q)
                if n < self._target:
                    time.sleep(SPIN)
                    continue
                due = now
            if now < due:
                remain = due - now
                if remain > 0.006:
                    time.sleep(remain - 0.004)
                elif remain > 0:
                    # 最后几毫秒自旋，保证出帧时刻准确
                    pass
                continue
            with self._lock:
                item = self._q.popleft() if self._q else None
            if item is None:
                # 欠载：不画，也不推进 due —— 下一帧到了立刻补上，避免攒欠账
                time.sleep(SPIN)
                continue
            try:
                self._on_frame(item)
            except Exception:
                pass
            due += self._period
            now = time.perf_counter()
            # 落后太多就重新对齐，别追赶式连发
            if now - due > 0.15:
                due = now + self._period


class PlayerStats:
    fps: float = 0.0
    kbps: float = 0.0
    dropped: int = 0
    frames: int = 0


class Player:
    """播放一路流（RTSP / SRT / HLS 都支持，默认优先 RTSP）。

    视频帧通过 ``on_frame(np.ndarray)`` 回调交给 GUI，音频通过 sounddevice 播放。
    断流会自己重连（指数退避），不需要上层轮询。
    """

    def __init__(self,
                 on_frame: Optional[Callable[[np.ndarray, int, int], None]] = None,
                 on_state: Optional[Callable[[str, str], None]] = None,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_stats: Optional[Callable[[PlayerStats], None]] = None,
                 max_width: int = PREVIEW_MAX_W,
                 max_height: int = PREVIEW_MAX_H,
                 audio: bool = True, latency_ms: int = 150,
                 hwdecode: bool = False,
                 decode_threads: int = 0,
                 max_fps: int = 0,
                 auto_reconnect: bool = True,
                 jitter: bool = True,
                 jitter_target: int = JITTER_TARGET):
        self.on_frame = on_frame or (lambda f, w, h: None)
        self.on_state = on_state or (lambda s, m: None)
        self.on_log = on_log or (lambda s: None)
        self.on_stats = on_stats or (lambda s: None)
        self.max_width = max_width
        self.max_height = max_height
        self.width = max_width
        self.height = max_height
        self.audio = audio
        self.latency_ms = latency_ms
        self.hwdecode = hwdecode
        self.decode_threads = int(decode_threads or 0)
        # 限制输出帧率（0 = 不限制）。宫格缩略图不需要 30fps，
        # 降到 15fps 能把缩放和色彩转换的负担减半。
        self.max_fps = int(max_fps or 0)
        # 实际使用的硬件解码后端（探测结果），空串表示走软解
        self._hw_backend = ""
        self.auto_reconnect = auto_reconnect
        self.jitter = jitter
        self.jitter_target = jitter_target
        self._paced: Optional[PacedBuffer] = None

        self._url = ""
        self._vproc: Optional[subprocess.Popen] = None
        self._aproc: Optional[subprocess.Popen] = None
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._stats = PlayerStats()
        self._t_last = time.time()
        self._frames_last = 0
        self._audio_stream = None
        self._audio_enabled = threading.Event()
        if audio:
            self._audio_enabled.set()
        self._state = "idle"
        self._stderr_buf: list[str] = []

    def set_audio_enabled(self, enabled: bool) -> None:
        """Mute or resume audio without restarting the video pipeline."""
        if enabled and self.audio:
            self._audio_enabled.set()
        else:
            self._audio_enabled.clear()

    # ------------------------------------------------------------------ #
    def _set_state(self, st: str, msg: str = "") -> None:
        self._state = st
        self.on_state(st, msg)

    @property
    def state(self) -> str:
        return self._state

    # ------------------------------------------------------------------ #
    def _input_args(self) -> list[str]:
        url = self._url
        if url.startswith("srt://"):
            # SRT 是 UDP，必须给足接收缓冲，否则一抖动就丢包
            return ["-fflags", "nobuffer", "-flags", "low_delay",
                    "-probesize", "1000000", "-analyzeduration", "1000000",
                    "-i", url]
        if url.startswith("rtsp://"):
            # TCP 传输：有反压不丢包，花屏概率最低
            return ["-rtsp_transport", "tcp",
                    "-fflags", "nobuffer", "-flags", "low_delay",
                    "-probesize", "1000000", "-analyzeduration", "1000000",
                    "-i", url]
        if url.startswith(("http://", "https://")):
            return ["-i", url]
        return ["-i", url]

    def _video_in_args(self) -> list[str]:
        """输入侧 + 解码器参数（不含 -i 的输出选项）。"""
        args = self._input_args()
        # 硬件解码：只读"已经探测好的结论"，绝不在起播路径上同步探测。
        # 首次探测要做软解/硬解 A/B 实测，要十几秒；放这里会让用户点了干等。
        # 所以这次先用软解把画面出来，同时后台预热，下次起播/重连自动加速。
        backend = ""
        if self.hwdecode:
            try:
                from .ffmpeg_util import cached_hwaccel, detect_hwaccel_async
                backend = cached_hwaccel(self._url)
                if not backend:
                    detect_hwaccel_async(self._url)
            except Exception:
                backend = ""
        if backend:
            idx = args.index("-i")
            extra = ["-hwaccel", backend]
            if backend in ("d3d11va", "dxva2"):
                # 让解码结果留在显存里做缩放，不来回拷内存
                extra += ["-hwaccel_output_format", "nv12"]
            args = args[:idx] + extra + args[idx:]
        elif self.decode_threads and self.decode_threads > 0:
            # 软解时按并发路数限制线程，免得几路互抢 CPU
            idx = args.index("-i")
            args = args[:idx] + ["-threads", str(self.decode_threads)] + args[idx:]
        self._hw_backend = backend
        return args

    def start(self, url: str) -> None:
        self.stop()
        self._url = url
        self._stop.clear()
        # 抖动缓冲要先于采集线程起来，否则最初几帧会直通出去
        self._start_paced()
        self._stats = PlayerStats()
        self._t_last = time.time()
        self._frames_last = 0
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

        # ---------- 1) 探测源尺寸，决定预览尺寸（避免帧边界错位） ---------- #
        self._set_state("connecting", "探测流信息…")
        # 这里原本写的是 [:-1]，但 _input_args() 末尾是 "-i", url 两个元素，
        # 只切掉最后一个等于把 url 切掉了、留下悬空的 "-i"，ffprobe 会报
        # "Argument 'v:0' provided as input filename" 并必然失败 —— 于是每次
        # 起播都要白等满 8 秒探测超时，这就是"加入房间很久才连上"的主因。
        # probe_video_size 内部会自己拼 "-i url"，所以这里只给选项部分。
        size = probe_video_size(url, input_args=self._input_args()[:-2])
        if size:
            self.width, self.height = fit_size(size[0], size[1],
                                               self.max_width, self.max_height)
            self.on_log(f"[player] 源 {size[0]}x{size[1]} → 预览 "
                        f"{self.width}x{self.height}")
        else:
            # 探测失败就退回上限值，仍按上限读（不写死 1280x720）
            self.width, self.height = fit_size(
                self.max_width, self.max_height,
                self.max_width, self.max_height)
            self.on_log(f"[player] 源尺寸探测失败，按 {self.width}x{self.height} 试读")

        # ---------------- 视频管道 ---------------- #
        # 硬件解码出来的帧在显存里，普通 -vf 滤镜链碰不到它，必须先
        # hwdownload 拉回内存，再缩放、转 rgb。否则会直接报
        # "Impossible to convert between the formats"。
        hw_prefix = ""
        if getattr(self, "_hw_backend", ""):
            hw_prefix = "hwdownload,format=nv12,"
        # 滤镜链顺序很关键：先 fps 降帧、再缩放、最后转色彩。
        # 降帧放在最前面，后面两步的工作量直接按帧数减少，省的是
        # 缩放和 yuv->rgb 转换的开销 —— 实测这两步占了大头，解码只占小头。
        chain = []
        if self.max_fps and self.max_fps > 0:
            chain.append(f"fps={self.max_fps}")
        chain.append(f"scale={self.width}:{self.height}:flags=fast_bilinear")
        vf = f"{hw_prefix}" + ",".join(chain)
        vcmd = [ffmpeg(), "-hide_banner", "-loglevel", "error",
                "-nostdin"] + self._video_in_args() + [
            "-an", "-sn", "-dn",
            "-vf", vf,
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}",
            "-"]
        self.on_log("[player] " + _mask(subprocess.list2cmdline(vcmd)))
        try:
            # stderr 绝对不能合进 stdout！stdout 是二进制 rawvideo，SRT 库会往
            # stderr 打 "RCV-DROPPED ..." 之类的警告，混进来就把帧边界全冲歪了
            # （表现为拉流成功但 Player 收到 0 帧）。这里单独读 stderr。
            self._vproc = subprocess.Popen(
                vcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=creation, bufsize=0)
        except OSError as exc:
            self._set_state("error", f"启动 ffmpeg 失败：{exc}")
            return

        # ---------------- 音频管道（可选） ---------------- #
        if self.audio:
            acmd = [ffmpeg(), "-hide_banner", "-loglevel", "error",
                    "-nostdin"] + self._input_args() + [
                "-vn", "-sn", "-dn",
                "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", "44100", "-ac", "2", "-"]
            try:
                self._aproc = subprocess.Popen(
                    acmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    creationflags=creation, bufsize=0)
            except OSError:
                self._aproc = None

        self._set_state("connecting", "连接中…")
        self._threads = [
            threading.Thread(target=self._video_loop, daemon=True, name="PlayerVideo"),
            threading.Thread(target=self._stderr_loop, daemon=True, name="PlayerStderr"),
        ]
        if self._aproc:
            self._threads.append(
                threading.Thread(target=self._audio_loop, daemon=True, name="PlayerAudio"))
        for t in self._threads:
            t.start()

    # ------------------------------------------------------------------ #
    def _emit_frame(self, arr: np.ndarray, w: int, h: int) -> None:
        """把一帧交给下游。开了抖动缓冲就入队，由节拍线程均匀放出。"""
        if self._paced is not None:
            # arr 来自 frombuffer，底层 buf 每帧都是新对象，入队不会被改写
            self._paced.push((arr, w, h))
        else:
            self.on_frame(arr, w, h)

    def _start_paced(self) -> None:
        if not self.jitter:
            return
        self._stop_paced()
        # 注意：PacedBuffer 出队时把 (arr, w, h) 当成一个整体交回来，
        # 必须在这里拆包，否则 on_frame 会收到 1 个参数而抛 TypeError，
        # 被 _run 里的兜底 except 吞掉 → 画面全黑但状态显示"播放中"。
        self._paced = PacedBuffer(lambda it: self.on_frame(*it),
                                  target=self.jitter_target)
        self._paced.start()

    def _stop_paced(self) -> None:
        pb = self._paced
        self._paced = None
        if pb is not None:
            try:
                pb.stop()
            except Exception:
                pass

    def _stderr_loop(self) -> None:
        """读 ffmpeg 的 stderr 打到日志（关键报错要能让用户看见）。"""
        proc = self._vproc
        if not proc or not proc.stderr:
            return
        for raw in iter(proc.stderr.readline, b""):
            if self._stop.is_set():
                break
            line = _ANSI.sub("", raw.decode("utf-8", "replace")).rstrip()
            if not line:
                continue
            # RCV-DROPPED / too late 是正常拥塞反馈，刷屏无用
            if "RCV-DROPPED" in line or "too late" in line:
                continue
            # 花屏类错误记下来，重连时判读
            self._stderr_buf.append(line)
            if len(self._stderr_buf) > 60:
                del self._stderr_buf[:20]
            self.on_log("[player] " + _mask(line))

    def stop(self) -> None:
        self._stop.set()
        # 先撤抖动缓冲：它持有 on_frame 回调，必须在 GUI 侧销毁前停掉，
        # 否则节拍线程可能往已释放的 QWidget 上画（Qt 会直接 0xC0000005）。
        self._stop_paced()
        for p in (self._vproc, self._aproc):
            if p and p.poll() is None:
                try:
                    p.kill()
                    # kill 后要回收，不然进程句柄悬着，ffmpeg 可能还占着
                    # 摄像头/网络句柄，下次拉流就报设备被占用。
                    p.wait(timeout=3)
                except (OSError, subprocess.TimeoutExpired):
                    pass
        for t in self._threads:
            t.join(timeout=2.0)
        self._threads = []
        self._close_audio()
        self._vproc = None
        self._aproc = None
        if self._state != "idle":
            self._set_state("stopped", "已停止")

    # ------------------------------------------------------------------ #
    def _video_loop(self) -> None:
        proc = self._vproc
        if not proc or not proc.stdout:
            return
        w, h = self.width, self.height
        frame_bytes = w * h * 3
        first = True
        while not self._stop.is_set():
            buf = _read_exact(proc.stdout, frame_bytes)
            if buf is None:
                break
            if first:
                first = False
                self._set_state("playing", "播放中")
            arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
            self._emit_frame(arr, w, h)
            # 统计
            self._stats.frames += 1
            now = time.time()
            dt = now - self._t_last
            if dt >= 1.0:
                self._stats.fps = (self._stats.frames - self._frames_last) / dt
                # 把抖动缓冲真正丢掉的帧数带出来，界面才知道"看着卡"
                # 到底是网络抖还是解码跟不上。
                if self._paced is not None:
                    self._stats.dropped = self._paced.dropped
                self._t_last = now
                self._frames_last = self._stats.frames
                self.on_stats(self._stats)
        if self._stop.is_set():
            return
        # 流结束：自己重连，指数退避
        if not self.auto_reconnect:
            self._set_state("reconnecting", "流中断")
            return
        # 退避上限放宽到 30s：对方只是没开播时，1.5s 一次的狂重试既刷屏
        # 又白跑 ffmpeg 进程。只有真的出过帧才把退避重置回起点。
        # 连续失败到上限就彻底停下并给个明白话，别让用户对着满屏 404 发呆。
        backoff = 1.5
        fails = 0
        max_fails = 6
        while not self._stop.is_set():
            self._set_state("reconnecting", f"{backoff:.0f}s 后重连…")
            if self._stop.wait(backoff):
                return
            self.on_log("[player] 重连流…")
            try:
                self._restart_video()
            except Exception as exc:
                self.on_log(f"[player] 重连失败：{exc}")
                backoff = min(backoff * 2, 30.0)
                continue
            proc = self._vproc
            if not proc or not proc.stdout:
                backoff = min(backoff * 2, 30.0)
                continue
            first = True
            got_frames = 0
            while not self._stop.is_set():
                buf = _read_exact(proc.stdout, frame_bytes)
                if buf is None:
                    break
                if first:
                    first = False
                    self._set_state("playing", "播放中")
                got_frames += 1
                arr = np.frombuffer(buf, dtype=np.uint8).reshape(h, w, 3)
                self._emit_frame(arr, w, h)
                self._stats.frames += 1
                now = time.time()
                dt = now - self._t_last
                if dt >= 1.0:
                    self._stats.fps = (self._stats.frames - self._frames_last) / dt
                    self._t_last = now
                    self._frames_last = self._stats.frames
                    self.on_stats(self._stats)
            if self._stop.is_set():
                return
            # 出过帧 = 上次连接是好的，退避归零；一帧没有 = 对方根本没在播，
            # 继续加倍等待，别每 1.5 秒起一个必然失败的 ffmpeg。
            if got_frames > 0:
                backoff = 1.5
                fails = 0
            else:
                fails += 1
                if fails >= max_fails:
                    self.on_log(f"[player] 连续 {fails} 次没连上，对方可能没在直播")
                    self.on_log("[player] 已停止重连。等对方开播后点「▶ 观看」重新连。")
                    self._set_state("error", "对方没在直播")
                    return
                backoff = min(backoff * 2, 30.0)

    def _restart_video(self) -> None:
        """只重启视频管道（音频管道另有一套，断了由 _audio_loop 自己处理）。"""
        old = self._vproc
        if old and old.poll() is None:
            try:
                old.kill()
            except OSError:
                pass
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        vcmd = [ffmpeg(), "-hide_banner", "-loglevel", "error",
                "-nostdin"] + self._video_in_args() + [
            "-an", "-sn", "-dn",
            "-vf", f"scale={self.width}:{self.height}:flags=fast_bilinear",
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}", "-"]
        self._vproc = subprocess.Popen(
            vcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=creation, bufsize=0)
        threading.Thread(target=self._stderr_loop, daemon=True,
                         name="PlayerStderr").start()

    def _audio_loop(self) -> None:
        proc = self._aproc
        if not proc or not proc.stdout:
            return
        try:
            import sounddevice as sd
        except Exception as exc:
            self.on_log(f"[player] sounddevice 不可用，仅出画面：{exc}")
            return
        try:
            stream = sd.RawOutputStream(
                samplerate=44100, channels=2, dtype="int16",
                blocksize=4096, latency="low")
            stream.start()
            self._audio_stream = stream
        except Exception as exc:
            self.on_log(f"[player] 打开音频输出失败：{exc}")
            return
        chunk = 4096 * 2 * 2  # frames * ch * bytes
        wrote = 0
        self.on_log("[player] 音频输出已就绪（44100Hz 立体声）")
        while not self._stop.is_set():
            data = _read_exact(proc.stdout, chunk)
            if data is None:
                break
            try:
                stream.write(data if self._audio_enabled.is_set()
                             else bytes(len(data)))
                wrote += 1
            except Exception as exc:  # noqa: BLE001
                self.on_log(f"[player] 音频写入失败：{exc}")
                break
        if wrote == 0 and not self._stop.is_set():
            self.on_log("[player] 音频管道没有产出任何数据（流里可能没有音轨）")
        self._close_audio()

    def _close_audio(self) -> None:
        s = self._audio_stream
        self._audio_stream = None
        if s is not None:
            try:
                s.stop()
                s.close()
            except Exception:
                pass


def build_stream_url(cred, camcode: str, prefer: str = "rtsp") -> str:
    """按协议偏好组装拉流地址。

    默认 RTSP：实测同为 720p30 一路流，SRT 只能拉 16 fps，RTSP/TCP 能到
    25-28 fps 且不花屏（TCP 有反压，不丢包）。
    """
    if prefer == "srt":
        return cred.srt_read_url(camcode)
    if prefer == "hls":
        return cred.hls_url(camcode)
    return cred.rtsp_url(camcode)
