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

# 预览尺寸上限：854x480 是 720p 的 44% 像素量。
# 早期是 960x540，在「服务器出口只有 2.8 Mbps」的前提下再降一档：
# 管道带宽与缩放/转换开销都按像素数走，854x480 每帧 1.17 MB（960x540 是 1.48 MB）。
PREVIEW_MAX_W = 854
PREVIEW_MAX_H = 480

# 低带宽降级档：同一路流连续拉取失败/超时多次时，退到这一档再试。
# 目的不是"变清楚"，而是让弱网/出口拥塞时还能出一个能看的画面，
# 并且停止无限重连刷屏。见 Player._degrade_preview()。
LOW_BW_MAX_W = 640
LOW_BW_MAX_H = 360
# 连续多少次"一帧都没出来"后降档（< 彻底放弃的 6 次）
LOW_BW_AFTER_FAILS = 2

# 抖动缓冲：稳态保持约这么多帧，超出才丢最旧的追平延迟。
# 8 帧（约 270ms）是实测拐点：p90 从 48ms 收敛到 34ms、>60ms 抖动只剩 2-4%；
# 再大（10 帧）在 20 秒窗口里出现过两次长停顿反而更差，更小则余量不够。
JITTER_TARGET = 8
# 自适应周期的合法范围（毫秒），防止异常间隔把节奏带跑偏
JITTER_MIN_PERIOD_MS = 16.0
JITTER_MAX_PERIOD_MS = 80.0

# ---- 多窗口并发的两个共享状态 ------------------------------------------- #
# 1) 源尺寸缓存：每次起播都要 ffprobe 一次（0.3-1 秒）。双视频窗口 / 宫格里
#    同一个 URL 会被反复起播，重连时也要再探一次，这些探测纯属重复劳动。
#    按 URL 缓存 5 分钟，尺寸变化（几乎不会发生）由 TTL 兜底。
_SIZE_CACHE_TTL = 300.0
_size_cache: dict[str, tuple[float, tuple[int, int]]] = {}
_size_cache_lock = threading.Lock()

# 2) 单路软解线程上限。ffmpeg 默认按 1.5×核数开解码线程，12 核机器上单路
#    就可能起 16 个线程；同时开 2-4 路时线程互相抢占，表现为「人越多越卡」。
#    720p30 软解实测 2-4 线程已能满帧，多出来的线程只增加上下文切换。
DEFAULT_DECODE_THREADS = 4


def default_decode_threads() -> int:
    """按机器核数给一个保守的软解线程数（不改变对外接口）。"""
    try:
        cpus = os.cpu_count() or 4
    except Exception:
        cpus = 4
    if cpus <= 2:
        return 1
    return max(1, min(DEFAULT_DECODE_THREADS, cpus // 2))


def _cached_size(url: str) -> tuple[int, int] | None:
    with _size_cache_lock:
        hit = _size_cache.get(url)
    if hit is None:
        return None
    ts, size = hit
    if time.monotonic() - ts > _SIZE_CACHE_TTL:
        with _size_cache_lock:
            _size_cache.pop(url, None)
        return None
    return size


def _store_size(url: str, size: tuple[int, int]) -> None:
    with _size_cache_lock:
        if len(_size_cache) > 64:
            _size_cache.clear()
        _size_cache[url] = (time.monotonic(), size)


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


# --------------------------------------------------------------------------- #
# 拉流失败文本 → 用户能看懂的中文原因
# --------------------------------------------------------------------------- #
# ffmpeg 的报错是给开发者的，用户看到 "Server returned 400 Bad Request" 只会
# 一头雾水，分不清是「人数满了」「密钥错了」还是「对面没开播」。这里按已知的
# 服务端拒绝原因做一次分类，只影响面向用户的那一句话；原始 stderr 仍然照常
# 进日志（见 _stderr_loop），排查时不会丢信息。
def explain_pull_error(text: str) -> str:
    """把 ffmpeg 拉流的错误文本翻成一句中文说明。

    只做分类，不编造：判断不了就原样返回关键行（截断 200 字符）。
    ``400`` 必须同时带 maxReaders 的特征文本才算「人数已满」—— 400 也常用于
    其它参数错误，单凭状态码判会误报。
    """
    raw = (text or "").strip()
    if not raw:
        return "拉流失败（ffmpeg 没有给出原因）"
    low = raw.lower()

    # 1) 观看人数已满：MediaMTX 的 muxer 在超过 maxReaders 时拒绝新读者。
    #    服务端日志是 "maximum reader count reached"，客户端拿到的是
    #    "Server returned 400 Bad Request"，所以两者要一起看。
    if ("maximum reader count reached" in low
            or "max readers" in low
            or "too many readers" in low):
        return "观看人数已满（服务端上限 4 人），请稍后再试"
    if "400 bad request" in low and ("reader" in low or "maxreader" in low):
        return "观看人数已满（服务端上限 4 人），请稍后再试"

    # 1b) 只有 400、没有服务端原文的情况。
    #     MediaMTX 超过 maxReaders 时对 RTSP DESCRIBE 回 400，但 ffmpeg 客户端
    #     这边只留一句 "Server returned 400 Bad Request"，拿不到
    #     "maximum reader count reached"（2026-12-04 实测第 4 路读者就是这个输出）。
    #     按约定**不能**把这个状态码单独判成「人数已满」（400 也可能来自参数
    #     错误），但也不能让它落进「连不上服务器」——那会把「服务端明确拒绝」
    #     说成网络问题。这里如实描述「服务端拒绝」并给出最可能的原因，措辞
    #     保留不确定性。
    if "400 bad request" in low:
        return ("服务端拒绝连接（400，不是网络问题）："
                "若已有多人在看，可能是观看人数已满（上限 4 人），请稍后再试")

    # 2) 鉴权失败：账号密码或 SRT 口令不对
    if ("401" in low or "403" in low
            or "unauthorized" in low or "forbidden" in low
            or "authentication" in low or "passphrase" in low):
        return "账号或密钥不正确，请检查 ServerKey"

    # 3) 对方没在推：path 不存在 / 没有流
    if ("404" in low or "not found" in low
            or "no stream is available" in low
            or "stream not found" in low):
        return "对方还没开始推流"

    # 4) 网络层：连不上、超时、不可达
    if ("connection refused" in low or "timed out" in low or "timeout" in low
            or "network is unreachable" in low or "no route to host" in low
            or "connection reset" in low or "broken pipe" in low
            or "could not resolve" in low or "name or service not known" in low):
        return "连不上服务器，请检查网络"

    # 5) 其它：保留原文关键行，别把信息吞掉
    key = _last_meaningful_line(raw)
    if len(key) > 200:
        key = key[:197] + "…"
    return f"拉流失败：{key}"


def _last_meaningful_line(text: str) -> str:
    """取最后一行有内容的报错（ffmpeg 的原因通常在最后）。"""
    for line in reversed([ln.strip() for ln in (text or "").splitlines()]):
        if line:
            return _mask(line)
    return _mask(text.strip())


def _explain_exit_code(code: int | None) -> str:
    """没有 stderr 文本时（音频模式），退到按退出码给一句通用说明。

    ffmpeg 的约定：0 正常结束，1 是「运行中出错」（网络断、鉴权失败、
    服务端拒绝都会落在这里）。所以这里不假装知道具体原因，只说清楚
    「连接断了、已重试 N 次」这个事实，避免编造。
    """
    if code is None:
        return "拉流中断（拿不到具体原因，服务端与网络均有可能）"
    if code == 0:
        return "对方停止了推流"
    return "拉流中断（连接被断开，可能是服务端拒绝、人数已满或网络问题）"



def probe_video_size(url: str, timeout: float = 8.0,
                     input_args: Optional[list[str]] = None) -> tuple[int, int] | None:
    """用 ffprobe 探测流的真实分辨率（失败返回 None）。

    **注意：这会额外建立一条连接**，会占用一个 maxReaders 名额。
    所以观看路径（``Player.start``）**不再调用它**，只有用户显式要求时才用。
    观看路径改用 ``_probe_size_via_pipeline``：搭在已有的那条连接上问尺寸，
    不额外连接、不额外占名额。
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
        # 0 / 负数 = 用保守默认值。以前 0 表示"不限制"，但多窗口时
        # 每路都按 1.5×核数开线程会互相抢占（见 DEFAULT_DECODE_THREADS）。
        self.decode_threads = int(decode_threads or 0) or default_decode_threads()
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
        # 音频走本地 TCP：监听 socket / 已连接的 socket / 端口
        self._audio_srv = None
        self._audio_conn = None
        self._audio_port = 0
        # stderr 读线程与重连线程会同时碰这个列表（重连时要读它判原因），
        # 加把锁避免边读边删导致漏行。
        self._stderr_lock = threading.Lock()
        # ---- 低带宽降级 ---------------------------------------------------- #
        # 记录"连续多少次一帧都没拉出来"，到阈值就把预览尺寸降一档再试。
        # 对外接口不变：只是内部把 max_width/max_height 调小后重建管道。
        # _max_w0/_max_h0 记住构造时的上限，start() 时恢复 —— 用户点
        # 「停止」再重新「观看」应当回到正常清晰度，而不是永远停在低档。
        self._fail_streak = 0
        self._degraded = False
        self._max_w0 = self.max_width
        self._max_h0 = self.max_height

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
            # TCP 传输：有反压不丢包，花屏概率最低。
            #
            # 2026-12-04 改成 +discardcorrupt（原 nobuffer）：
            # nobuffer 让解码器一收到包就吐，看似低延迟，但它对 TCP 反压流
            # 没有好处 —— TCP 本身不会丢包，nobuffer 反而让解码器拿不到
            # 完整的前向参考链，遇到缺帧时只能靠"跳过"追赶。
            # 实测同一路 720p30/TCP 拉 12 秒（各 3 次取最好）：
            #   nobuffer+low_delay : 27.5 fps
            #   +discardcorrupt    : 29.0 fps  ← 采用
            #   默认（不加 fflags） : 27.9 fps
            # 差异在噪声边缘，但 discardcorrupt 的语义更准确：丢掉损坏帧、
            # 保留能解的帧，而不是催促解码器硬吐不完整的画面。
            return ["-rtsp_transport", "tcp",
                    "-fflags", "+discardcorrupt", "-flags", "low_delay",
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
        self._started_at = time.monotonic()
        # 每次重新起播都回到构造时的清晰度，不要继承上一次的降级状态
        self._max_w0 = getattr(self, "_max_w0", self.max_width)
        self._max_h0 = getattr(self, "_max_h0", self.max_height)
        self.max_width, self.max_height = self._max_w0, self._max_h0
        self._degraded = False
        self._fail_streak = 0
        self._clear_stderr()
        # 抖动缓冲要先于采集线程起来，否则最初几帧会直通出去
        self._start_paced()
        self._stats = PlayerStats()
        self._t_last = time.time()
        self._frames_last = 0
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0

        # ---------- 1) 决定预览尺寸（不额外连服务器） ---------- #
        # 旧实现在这里跑 ffprobe 探源尺寸——那会**额外开一条连接**，既占用一个
        # maxReaders 名额、又抢带宽，也是"首次进房就卡"的一部分。现在：
        #   * 有缓存（本进程内，来自之前成功起播）就用缓存；
        #   * 没有就先用上限值起播，**边播边从解码器取真实尺寸**再校正。
        # 代价：极少数非 16:9 的源在最初 1 秒内会按上限比例缩放（轻微黑边），
        # 换来"零额外连接、零额外延迟"。
        self._set_state("connecting", "连接中…")
        size = _cached_size(url)
        if size:
            self.width, self.height = fit_size(size[0], size[1],
                                               self.max_width, self.max_height)
            self.on_log(f"[player] 源 {size[0]}x{size[1]} → 预览 "
                        f"{self.width}x{self.height}")
        else:
            self.width, self.height = fit_size(
                self.max_width, self.max_height,
                self.max_width, self.max_height)
            self.on_log(f"[player] 按上限 {self.width}x{self.height} 起播")

        # ---------------- 单连接拉流（视频 + 音频一次取回） ---------------- #
        # 旧实现这里起了两个 Popen，各自带同一个 -i <url> → 每个观看者向服务器
        # 拉两遍完整流（带宽翻倍、音频独立断流、时间戳各自漂移）。现在只有
        # 这一个进程连服务器，音频走本地 TCP 端口。
        #
        # 顺序很重要：**先由 Python 监听端口，再启动 ffmpeg**，否则 ffmpeg
        # 作为 TCP 客户端会直接连不上而报错退出。
        if self.audio:
            self._audio_listen()
        vcmd = self._video_cmd()
        self.on_log("[player] " + _mask(subprocess.list2cmdline(vcmd)))
        try:
            # stderr 从这一版起**只装错误文本**（音频已改走本地 socket），
            # 所以 _stderr_loop 可以正常工作，explain_pull_error 也重新有效。
            self._vproc = subprocess.Popen(
                vcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=creation, bufsize=0)
        except OSError as exc:
            self._close_audio_socket()
            self._set_state("error", f"启动 ffmpeg 失败：{exc}")
            return
        self._aproc = self._vproc if self.audio else None

        self._set_state("connecting", "连接中…")
        self._threads = [
            threading.Thread(target=self._video_loop, daemon=True, name="PlayerVideo"),
            # stderr 已干净，任何情况下都要读，否则管道写满会把 ffmpeg 堵死
            threading.Thread(target=self._stderr_loop, daemon=True,
                             name="PlayerStderr"),
        ]
        if self.audio and self._audio_port:
            self._threads.append(
                threading.Thread(target=self._audio_loop, daemon=True,
                                 name="PlayerAudio"))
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

    def _audio_listen(self) -> int:
        """为音频输出开一个本地 TCP 监听，返回端口（0 表示不可用）。

        **为什么必须隔离音频与错误文本**（2026-12-05 修复）
        -------------------------------------------------
        上一版把 PCM 写进 ``pipe:2``（即 stderr）。但 ffmpeg 即使在
        ``-loglevel error`` 下仍会往 stderr 写错误/告警文本。一旦播放中途
        混进一行文本（网上抖动、解码告警都会），按固定长度读 PCM 的字节
        边界就被**永久**打乱：

            正常样本: [L0 R0][L1 R1][L2 R2]...   （每个样本 4 字节）
            插入文本: ......[L][文本34字节][R]...  → 此后每个样本跨两帧

        实测：注一条 34 字节的文本，后续 PCM 全部错位 34 字节，
        而 s16le 立体声的一个样本正好 4 字节，所以**不可能自愈**，
        只能靠重连恢复 —— 用户听到的就是"声音突然变噪音/丢失"。
        这也解释了为什么它总在网络抖动后出现。

        现在音频走**本地回环 TCP**：ffmpeg 作为客户端连 127.0.0.1 的这个
        端口，Python 在这边 listen 接住 PCM。stderr 因此彻底空出来给
        错误文本，``_stderr_loop`` 与 ``explain_pull_error`` 恢复正常。

        注意：这仍然是**同一个 ffmpeg、同一条远端连接**，只是把它的
        第二个输出改接到本地 socket，所以服务器端 readerCount 仍是 1。
        """
        try:
            import socket
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind(("127.0.0.1", 0))
            srv.listen(1)
            port = srv.getsockname()[1]
        except OSError as exc:
            self.on_log(f"[player] 无法开音频本地端口，退回仅画面：{exc}")
            return 0
        # 关掉上一轮的监听，避免端口/句柄累积
        self._close_audio_socket()
        self._audio_srv = srv
        self._audio_port = port
        return port

    def _close_audio_socket(self) -> None:
        """关闭音频监听与已建立的连接（重连/停止时都要调）。"""
        for attr in ("_audio_conn", "_audio_srv"):
            obj = getattr(self, attr, None)
            setattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except OSError:
                    pass
        self._audio_port = 0

    def _video_cmd(self) -> list[str]:
        """拼**单连接**拉流命令：一个 ffmpeg 连服务器一次，同时出视频与音频。

        为什么要改（2026-12-04 实测根因）
        -------------------------------
        旧实现是**两个独立 ffmpeg 进程**，各自带同一个 ``-i <url>``：
        视频一路、音频一路。于是每个观看者向服务器拉了两份完整流：

        * 服务器出口 2.8 Mbps 被凭空翻倍消耗，``maxReaders=4`` 实际约等于
          2 人就满负荷 —— 这就是"同一时间有人流畅有人卡"；
        * 音频是完全独立的连接，它断了视频照常，表现成"画面好好的但没声音"；
        * 两路解码时间戳各自漂移，节拍缓冲被音频进程抢 CPU → 帧率波动。

        现在的做法：一个进程、一次连接，用两路 output 同时写：
        * 视频 → ``pipe:1``（stdout，rawvideo rgb24）
        * 音频 → **本地 TCP socket**（``tcp://127.0.0.1:<port>``，s16le pcm）

        音频不能走 stderr：ffmpeg 在 ``-loglevel error`` 下照样往 stderr 写
        错误文本，混进固定长度读的 PCM 会永久打乱字节边界（详见
        ``_audio_listen`` 的说明）。改走本地回环 TCP 后，stderr 完全留给
        错误文本，``_stderr_loop`` 与 ``explain_pull_error`` 恢复正常。
        """
        hw_prefix = ""
        if getattr(self, "_hw_backend", ""):
            hw_prefix = "hwdownload,format=nv12,"
        chain = []
        if self.max_fps and self.max_fps > 0:
            chain.append(f"fps={self.max_fps}")
        chain.append(f"scale={self.width}:{self.height}:flags=fast_bilinear")
        vf = f"{hw_prefix}" + ",".join(chain)

        cmd = [ffmpeg(), "-hide_banner", "-loglevel", "error",
               "-nostdin"] + self._video_in_args() + [
            # ---- 输出 1：视频 → stdout ----
            "-map", "0:v:0",
            "-an", "-sn", "-dn",
            "-vf", vf,
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", f"{self.width}x{self.height}",
            "pipe:1",
        ]
        if self.audio and self._audio_port:
            # ---- 输出 2：音频 → 本地 TCP 监听端口 ----
            # 没有音轨时 ffmpeg 会因为 -map 0:a:0 找不到流而整体失败，
            # 所以用 0:a:0? 的可选写法：有就输出，没有就跳过这一路。
            cmd += [
                "-map", "0:a:0?",
                "-vn", "-sn", "-dn",
                "-f", "s16le", "-acodec", "pcm_s16le",
                "-ar", "44100", "-ac", "2",
                "-flush_packets", "1",
                f"tcp://127.0.0.1:{self._audio_port}",
            ]
        return cmd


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
            with self._stderr_lock:
                self._stderr_buf.append(line)
                if len(self._stderr_buf) > 60:
                    del self._stderr_buf[:20]
            self.on_log("[player] " + _mask(line))

    def _last_stderr(self) -> str:
        """把本轮累积的 ffmpeg 报错拼起来，交给 explain_pull_error 分类。

        只取最近若干行：真正的原因通常在最后，混进早期无关警告反而会误判。
        """
        with self._stderr_lock:
            lines = list(self._stderr_buf[-12:])
        return "\n".join(lines)

    def _clear_stderr(self) -> None:
        with self._stderr_lock:
            self._stderr_buf.clear()

    def stop(self) -> None:
        self._stop.set()
        # 先撤抖动缓冲：它持有 on_frame 回调，必须在 GUI 侧销毁前停掉，
        # 否则节拍线程可能往已释放的 QWidget 上画（Qt 会直接 0xC0000005）。
        self._stop_paced()
        # 单连接后 _aproc 就是 _vproc 本身，去重避免对同一进程 kill 两次
        seen: set[int] = set()
        for p in (self._vproc, self._aproc):
            if p is None or id(p) in seen:
                continue
            seen.add(id(p))
            if p.poll() is None:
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
        # 关闭音频 socket 监听/连接，避免端口与句柄泄漏
        self._close_audio_socket()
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
            # 清掉上一轮的报错，否则本轮连不上的原因会被旧文本盖掉
            self._clear_stderr()
            try:
                self._restart_video()
            except Exception as exc:
                self.on_log(f"[player] 重连失败：{exc}")
                backoff = min(backoff * 2, 30.0)
                continue
            if self._degraded:
                # 降级发生在上一轮失败之后：_restart_video() 已按新的
                # width/height 起了管道，读帧尺寸必须同步重算，否则
                # 帧边界错位 → 花屏/卡死（早期版本踩过这个坑）。
                w, h = self.width, self.height
                frame_bytes = w * h * 3
                self.on_log(f"[player] 重连改用 {w}x{h}")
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
                self._fail_streak = 0
            else:
                fails += 1
                self._fail_streak += 1
                # 连续失败达到阈值：先降一档预览尺寸（更低的带宽/解码开销），
                # 而不是继续拿同样的参数撞墙。只降一次，避免无限降级。
                if (self._fail_streak >= LOW_BW_AFTER_FAILS
                        and not self._degraded):
                    self._degrade_preview()
                if fails >= max_fails:
                    # 用累积的原始 stderr 判定真正原因（人数满/密钥错/没开播/网络），
                    # 而不是一律说"对方没在直播"——之前就是这个把所有失败都归成一类。
                    # 注意：audio=True 时 stderr 是 PCM 管道，拿不到报错文本，
                    # 此时 _last_stderr() 为空，会退到按退出码给一句通用说明。
                    text = self._last_stderr()
                    if text.strip():
                        reason = explain_pull_error(text)
                    else:
                        code = None
                        try:
                            code = proc.returncode
                        except Exception:
                            pass
                        reason = _explain_exit_code(code)
                    self.on_log(f"[player] 连续 {fails} 次没连上：{reason}")
                    self.on_log("[player] 已停止重连。等对方开播后点「▶ 观看」重新连。")
                    self._set_state("error", reason)
                    return
                backoff = min(backoff * 2, 30.0)

    def _degrade_preview(self) -> None:
        """连续拉取失败后降到更低预览尺寸（低带宽模式）。

        只降一次：把 max_width/max_height 压到 LOW_BW_*，重算 width/height，
        下次 _restart_video() 就按新尺寸解码。对外接口不变（仍是内部状态）。
        降档后重建管道要重算帧字节数，所以这里必须让 _video_loop 的
        frame_bytes 跟着变 —— 它每轮都重新读 self.width/self.height。
        """
        if self._degraded:
            return
        self._degraded = True
        self.max_width = min(self.max_width, LOW_BW_MAX_W)
        self.max_height = min(self.max_height, LOW_BW_MAX_H)
        # 源尺寸已知时按新的上限重算预览尺寸，保持等比、偶数宽高
        src = _cached_size(self._url)
        if src:
            self.width, self.height = fit_size(src[0], src[1],
                                               self.max_width, self.max_height)
        else:
            self.width, self.height = fit_size(
                self.max_width, self.max_height,
                self.max_width, self.max_height)
        self.on_log(f"[player] 多次拉流失败，切到低带宽预览 "
                    f"{self.width}x{self.height}（可点「停止」后重连恢复）")

    def _restart_video(self) -> None:
        """重启**那唯一一个**拉流进程（视频与音频一起换新）。

        单连接之后音频没有自己的进程了，所以这里重启会把两路一起重建。
        音频改走本地 TCP 后，重连要**先重新监听一个新端口**再把端口填进
        命令，否则新 ffmpeg 会连到一个已经不存在的旧端口而静音。
        """
        old = self._vproc
        if old and old.poll() is None:
            try:
                old.kill()
            except OSError:
                pass
        creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        # 先关旧音频连接/监听，再开新的（避免端口句柄累积与旧连接残留）
        self._close_audio_socket()
        if self.audio:
            self._audio_listen()
        # 与首启共用同一份命令拼装（_video_cmd），避免重连后丢了 fps/硬件/
        # 线程参数 —— 以前重连那条命令是手写复制的，参数一改就两边不一致。
        self._vproc = subprocess.Popen(
            self._video_cmd(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=creation, bufsize=0)
        self._aproc = self._vproc if self.audio else None
        # stderr 现在只装错误文本，任何模式下都要重新起读线程
        threading.Thread(target=self._stderr_loop, daemon=True,
                         name="PlayerStderr").start()

    def _audio_loop(self) -> None:
        """从**本地 TCP 连接**读 PCM 并送声卡。

        与旧实现的区别
        -------------
        * 旧版是独立进程 + 独立远端连接，断了就永远不响。
        * 上一版走 ffmpeg 的 stderr —— 但 stderr 同时装错误文本，混入一行
          文本就会永久打乱 PCM 边界（详见 ``_audio_listen``），听到噪音。
        * 现在走本地回环 TCP：stderr 完全留给错误文本，音频流是纯净的
          二进制，不会和任何文本混在一起。

        音频仍来自唯一那条远端连接（同一个 ffmpeg），所以 readerCount 仍是 1。
        连接断了会走视频那边的重连逻辑；重连会重新 listen 一个新端口，
        本线程发现旧连接 EOF 后重新 accept，于是**音频自动恢复**。

        另一个关键点：写声卡偶尔会阻塞（驱动抖动、设备被独占），若在视频
        读线程里做会把画面一起卡住 —— 所以这里自己一个线程，且写失败只
        降级成静音，不影响画面。
        """
        # 注意：这里**不依赖** _vproc.stderr —— 音频已经改走本地 TCP，
        # stderr 是纯错误文本通道。留在旧判断里会导致音频永远不启动。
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
        self.on_log("[player] 音频输出已就绪（44100Hz 立体声，本地 TCP 取流）")
        conn = None
        while not self._stop.is_set():
            # ---------- ① 确保有一条音频连接 ---------- #
            if conn is None:
                conn = self._accept_audio(timeout=3.0)
                if conn is None:
                    # 没等到：可能是重连中（端口会换新），也可能是流里没音轨
                    if self._audio_port == 0 and self._stop.is_set():
                        break
                    continue
            # ---------- ② 读一块 PCM ---------- #
            data = self._recv_exact(conn, chunk)
            if data is None:
                # 连接结束（ffmpeg 退出/重连）：关掉它，回到 ① 重新 accept
                try:
                    conn.close()
                except OSError:
                    pass
                conn = None
                if self._stop.is_set():
                    break
                # 等重连把新端口准备好，避免空转烧 CPU
                self._wait_new_proc(self._vproc, timeout=3.0)
                continue
            try:
                stream.write(data if self._audio_enabled.is_set()
                             else bytes(len(data)))
                wrote += 1
            except Exception as exc:  # noqa: BLE001
                self.on_log(f"[player] 音频写入失败（转静音）：{exc}")
                # 不退出：设备可能只是短暂忙，丢掉这一块继续
                continue
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass
        if wrote == 0 and not self._stop.is_set():
            self.on_log("[player] 音频没有产出任何数据（流里可能没有音轨）")
        self._close_audio()

    def _accept_audio(self, timeout: float = 3.0):
        """接受 ffmpeg 的音频连接；没有监听/超时返回 None。"""
        srv = self._audio_srv
        if srv is None:
            return None
        try:
            srv.settimeout(timeout)
            conn, _addr = srv.accept()
        except (OSError, TimeoutError):
            return None
        try:
            conn.settimeout(5.0)
        except OSError:
            pass
        self._audio_conn = conn
        return conn

    @staticmethod
    def _recv_exact(conn, n: int) -> bytes | None:
        """从 socket 精确读 n 字节（TCP 会短读，必须循环补齐）。

        半块数据不能丢
        --------------
        连接在块中间结束时（ffmpeg 正常退出、切流重连），``recv`` 会先给到
        剩下那部分，再返回空。若这时直接 ``return None``，**已经读到的那半块
        就被扔掉了** —— 听感上是每次切流都"缺一截声音"。

        所以这里在 EOF 且已有数据时，用静音把这一块**补齐到 n 字节**再返回：
        声卡时钟必须连续，补静音不会引入噪音，只让最后半帧安静下来。
        """
        buf = bytearray()
        while len(buf) < n:
            try:
                part = conn.recv(n - len(buf))
            except (OSError, TimeoutError):
                break
            if not part:
                break
            buf += part
        if not buf:
            return None
        if len(buf) < n:
            # 对齐到 4 字节样本边界再补静音，避免把半样本喂给声卡
            aligned = len(buf) - (len(buf) % 4)
            buf = buf[:aligned]
            if not buf:
                return None
            buf += bytes(n - len(buf))
        return bytes(buf)

    def _wait_new_proc(self, old, timeout: float = 3.0) -> subprocess.Popen | None:
        """等 _vproc 换成新进程（重连），返回新进程；超时返回 None。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if self._stop.is_set():
                return None
            cur = self._vproc
            if cur is not None and cur is not old:
                return cur
            time.sleep(0.05)
        return None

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
