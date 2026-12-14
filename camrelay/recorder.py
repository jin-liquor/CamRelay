"""发送端：本地分段录制 + 加密推流（单一 ffmpeg 进程，两路编码）。

关键实测依据
-----------
* 走 ``-vcodec mjpeg`` 采集（720p YUV 只有 10fps，MJPEG 才有 30fps）。
* 分段必须用 **TS**：MP4 崩溃后 moov 丢失整段报废，TS 强杀后仍可播。
* ``tee`` 里给每个 slave 加 ``onfail=ignore``：断网时本地录制不受影响。
* tee 里 Windows 路径的盘符冒号要转义成 ``E\\:``。
* ``segment_atclocktime=1`` + ``segment_time=3600``：每小时整点切一段。

两个致命的 tee 陷阱（都实测复现过）
----------------------------------
1. **推流 tee 不能只有 SRT 一个 slave。** 端点不可达时 tee 报
   ``All tee outputs failed`` 然后整个 ffmpeg 进程退出（exit=-5），本地录制
   跟着断。必须再挂一个 ``[f=null:onfail=ignore]-`` 兜底，日志才只是
   ``Slave muxer #0 failed: I/O error, continuing with 1/2 slaves``，进程存活。
   本地 tee 同理，也挂一个 null 兜底。
2. **不能用两个独立的 ``-f`` 输出。** 各编各的时推流端点一挂就
   ``Error sending frames to consumers: I/O error`` 整进程崩（实测）。

流分离（本地 vs 上传）的依据
---------------------------
实测（``_bench_quality.py``，真实 720p 素材 60 秒）：
* 本地 crf23 g60 录制：PSNR 48.9，约 1018 kbps —— 画质优先，硬盘便宜。
* 上传 900k + ``ref=1:bframes=0:keyint=30``：PSNR 44.7，410 MB/h。
  比本地码率低约 40%（流量省 40%）；且 ref=1 / 无 B 帧 / 1 秒一个 IDR，
  丢包后最多花屏 1 秒就恢复（原来 g=60 要等 2 秒，长参考链让绿块更久）。
* CPU（12 核，720p30 20 秒）：单编码 crf26 峰值 281%，双编码 crf23+900k
  峰值 234% —— 分离两路**没有** CPU 代价，第二路用 ultrafast/ref1 很便宜。

带宽天花板（2026-12-04 实测，决定了上面默认值为什么是 600k 而不是 900k）
-------------------------------------------------------------------------
云端服务器出口实测只有 **353 KB/s ≈ 2.8 Mbps**（ssh 传输 20 MB 实测；同时
CPU 仅 3%、磁盘 582 MB/s，都不是瓶颈 —— 瓶颈就是出网带宽）。MediaMTX 只转发
不转码，所以「N 个人同时看」的代价就是 N × 推流码率：

    可支撑人数 ≈ 出口带宽 ÷ (视频码率 + 音频码率)

900k + 64k = 964 kbps 时，2.8 Mbps 只够 2.9 个人；降到 600k + 32k = 632 kbps
后够 4.4 个人，配合 ``maxReaders: 4`` 正好把出口吃满而不过载。
这是**缓解不是根治**：真要更多人同时看，只能升带宽或改架构。
"""

from __future__ import annotations

import os
import re
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from . import camwho
from .credentials import ServerCred, camcode_to_path
from .ffmpeg_util import _mask, ffmpeg, ffmpeg_version, ffprobe

_ANSI = re.compile(r"\x1b\[[0-9;]*m")

# ffmpeg 因为 -use_wallclock_as_timestamps + -copyts 会刷大量
# "Non-monotonous DTS ... changing to ..." 警告。这是它自己校正时间戳的
# 正常行为，出帧不受影响，但会把界面日志刷满，所以计数后丢弃。
_NOISE = re.compile(r"Non-monotonous DTS|Non-monotonic DTS"
                    r"|changing to \d+ in stream|Last message repeated")

@dataclass
class RecordOptions:
    device_video: str = "1080P USB Camera"
    device_audio: str = "麦克风 (1080P USB Camera-Audio)"
    width: int = 1280
    height: int = 720
    fps: int = 30
    # ---- 本地录制：画质优先（硬盘便宜）。crf23 PSNR 48.9，实测约 1018 kbps。
    crf: int = 23
    preset: str = "veryfast"
    segment_seconds: int = 3600
    out_dir: str = ""
    has_audio: bool = True
    # ---- 上传：码率优先（流量贵）。默认 600k，见下方「带宽天花板」说明。
    push_bitrate_k: int = 600
    # 1 秒一个 IDR + ref=1 + 无 B 帧 → 丢包最多花屏 1 秒
    upload_keyint: int = 30
    # 上传音频 32k：语音/环境声够用，比原来的 64k 省一半。
    # 600k + 32k = 632 kbps，是「服务器 2.8 Mbps 出口 ÷ 4 人」的预算来源。
    push_audio_k: int = 32


class Recorder:
    """管理一个长期的 ffmpeg 录制/推流进程，带自动重连与分段后处理。"""

    def __init__(self, opts: RecordOptions,
                 on_log: Optional[Callable[[str], None]] = None,
                 on_segment: Optional[Callable[[Path], None]] = None,
                 on_state: Optional[Callable[[str, str], None]] = None):
        self.opts = opts
        self.on_log = on_log or (lambda s: None)
        self.on_segment = on_segment or (lambda p: None)
        self.on_state = on_state or (lambda st, msg: None)

        self._proc: Optional[subprocess.Popen] = None
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._backoff = 1.0
        self._cred: Optional[ServerCred] = None
        self._camcode = ""
        self._push_enabled = False
        self._push_url = ""
        self._seen_segments: set[str] = set()
        self._noise = 0                 # 被吞掉的时间戳警告条数
        self._holder_logged = False     # 本轮是否已报告过占用者
        self._state = "idle"
        # ---- 推流开关热切换（set_push）--------------------------------- #
        # tee 的 slave 列表在 ffmpeg 启动时就固定了，运行中无法增删输出，
        # 所以「录制中开/关推流」只能重启采集进程：本地输出目录、分段模板
        # 都不变，本地录制保持连续（同一条 cam_*.ts 序列继续），代价是重启
        # 期间有约 1-3 秒断点（相机被重新打开）。见 set_push()。
        # _push_gen 递增一次 = 需要按新的推流状态重起一轮采集。
        self._push_gen = 0
        self._push_error = ""

    # ------------------------------------------------------------------ #
    @property
    def state(self) -> str:
        return self._state

    @property
    def push_enabled(self) -> bool:
        """当前是否在向云端推流（供界面/云端回执查询）。"""
        return bool(self._push_enabled and self._push_url)

    @property
    def upload_kbps(self) -> int:
        """上传路的总码率预算（视频 + 音频），用于日志与带宽核算。"""
        audio = self.opts.push_audio_k if self.opts.has_audio else 0
        return int(self.opts.push_bitrate_k) + int(audio)

    def _set_state(self, st: str, msg: str = "") -> None:
        self._state = st
        self.on_state(st, msg)

    # ------------------------------------------------------------------ #
    # ------------------------------------------------------------------ #
    @staticmethod
    def _queue_opt() -> list[str]:
        """``-thread_queue_size`` 只在 FFmpeg 8 及更早版本可用。

        FFmpeg 9 把它从输入选项改成了 muxer 选项，写在 ``-i`` 前面会直接
            Option thread_queue_size ... cannot be applied to input url ...
            Error opening input files: Invalid argument
        9 的 dshow 采集队列本身够用（实测 30fps 稳定出段），所以直接不加。
        """
        major, _minor = ffmpeg_version()
        if major and major >= 9:
            return []
        return ["-thread_queue_size", "1024"]

    def build_cmd(self) -> list[str]:
        o = self.opts
        out_dir = Path(o.out_dir)
        out_dir.mkdir(parents=True, exist_ok=True)

        cmd = [ffmpeg(), "-hide_banner", "-loglevel", "info",
               "-stats_period", "2"]

        # --- 输入：视频（MJPEG，必须用 -vcodec 而非 -pixel_format） -------- #
        #
        # -use_wallclock_as_timestamps 1 是「画面一顿一顿」的关键修复，原因如下：
        # dshow 采集过来的包本身没有可靠时间戳。同时打开麦克风时，ffmpeg 拿不到
        # 可信的 dts 就会先把帧攒在内部队列里，等到攒够一批再统一发出。实测现象是
        # 平均每 16 帧成簇到达、中间夹 200-500ms 空档（std 92ms），观看端看着就是
        # 卡顿，但帧率统计仍是 33fps，所以只看 fps 完全看不出问题。
        # 让每帧按真实到达时刻打时间戳后，成簇降到 1.4 帧、空档归零、std 降到 20ms。
        # 两路输入都必须加，只加一路无效（实测）。配合输出端的 -copyts 生效。
        cmd += ["-use_wallclock_as_timestamps", "1"]
        cmd += self._queue_opt()
        cmd += ["-f", "dshow",
                "-video_size", f"{o.width}x{o.height}",
                "-framerate", str(o.fps),
                "-vcodec", "mjpeg",
                "-i", f"video={o.device_video}"]

        # --- 输入：音频 --------------------------------------------------- #
        if o.has_audio:
            cmd += ["-use_wallclock_as_timestamps", "1"]
            cmd += self._queue_opt()
            cmd += ["-f", "dshow", "-i", f"audio={o.device_audio}"]

        # --- 映射 --------------------------------------------------------- #
        cmd += ["-map", "0:v"]
        if o.has_audio:
            cmd += ["-map", "1:a"]

        # -copyts 沿用上面的 wallclock 时间戳；不保留的话 ffmpeg 会重新推 dts，
        # 又退回到成簇发送（实测每簇涨到 50 帧、13 次 >150ms 停顿）。
        # -max_interleave_delta 0 让音视频不做缓冲对齐，进一步压平突发。
        cmd += ["-copyts", "-max_interleave_delta", "0", "-fps_mode", "passthrough"]

        # ============ 输出 1：本地 TS 分段（高质量，画质优先） ============ #
        cmd += [
            "-c:v", "libx264",
            "-preset", o.preset,
            "-tune", "zerolatency",
            "-crf", str(o.crf),
            "-maxrate", "2500k", "-bufsize", "5000k",
            "-g", str(o.fps * 2),
            "-pix_fmt", "yuv420p",
        ]
        if o.has_audio:
            cmd += ["-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2"]

        # tee 的 slave 参数里，路径必须用**正斜杠**且只转义盘符冒号：E:/x -> E\:/x。
        # 用反斜杠（E\:\\workspace\\...）会被 ffmpeg 的反斜杠转义吃掉，变成
        # 'E:workspaceCamRelay_t2cam_...ts' 这种畸形路径（实测踩过）。
        seg_tpl = (out_dir / "cam_%Y%m%d_%H%M%S.ts").as_posix().replace(":", r"\:", 1)
        seg_slave = (
            f"[f=segment:segment_time={o.segment_seconds}"
            f":segment_atclocktime=1:reset_timestamps=1"
            f":segment_format=mpegts:strftime=1:onfail=ignore]{seg_tpl}"
        )
        # null 兜底：磁盘写失败时 tee 仍有存活 slave，避免整进程退出
        cmd += ["-f", "tee", seg_slave + "|[f=null:onfail=ignore]-"]

        # ====== 输出 2：上传流（低码率 + 1 秒 IDR，省流量、丢包快恢复） ====== #
        if self._push_enabled and self._push_url:
            kb = o.push_bitrate_k
            cmd += ["-map", "0:v",
                    "-c:v", "libx264",
                    "-preset", "ultrafast",          # 上传路编码便宜
                    "-tune", "zerolatency",
                    # 2-pass 不做，用 capped CBR：maxrate == bitrate 保证不会
                    # 在复杂画面冲高峰把 2.8 Mbps 出口挤爆。
                    "-b:v", f"{kb}k",
                    "-maxrate", f"{kb}k",
                    "-bufsize", f"{kb * 4 // 3}k",
                    "-g", str(o.upload_keyint),
                    # ref=1 无 B 帧：参考链不跨 GOP，丢包后 1 秒 IDR 即可恢复
                    "-x264-params",
                    (f"ref=1:bframes=0:scenecut=0:keyint={o.upload_keyint}"
                     f":min-keyint={o.upload_keyint}"),
                    "-pix_fmt", "yuv420p"]
            if o.has_audio:
                cmd += ["-map", "1:a", "-c:a", "aac",
                        "-b:a", f"{o.push_audio_k}k",
                        "-ar", "44100", "-ac", "2"]
            # tee 用 ':' 分隔 slave 参数，而 SRT URL 的 streamid 里也全是 ':'。
            # 不转义的话 tee 会把 URL 从第一个 ':' 处截断，报
            # "Slave muxer #1 failed: I/O error"（实测踩过）。
            push_slave = (
                f"[f=mpegts:onfail=ignore]{self._push_url.replace(':', r'\:')}"
                f"|[f=null:onfail=ignore]-"
            )
            cmd += ["-f", "tee", push_slave]

        return cmd

    # ------------------------------------------------------------------ #
    def start(self, cred: ServerCred | None, camcode: str, push: bool = True) -> None:
        """启动录制（可选同时推流）。"""
        self._cred = cred
        self._camcode = camcode
        self._push_enabled = bool(push and cred and camcode)
        self._push_error = ""
        self._push_url = (
            cred.srt_publish_url(camcode) if self._push_enabled else ""
        )
        self._stop.clear()
        self._push_gen = 0
        self._backoff = 1.0
        self._thread = threading.Thread(target=self._run_loop, daemon=True,
                                       name="RecorderLoop")
        self._thread.start()

    # ------------------------------------------------------------------ #
    # 推流热开关
    # ------------------------------------------------------------------ #
    def set_push(self, enabled: bool) -> bool:
        """在**本地录制不中断**的前提下开/关推流。

        实现取舍（必须知道）
        -------------------
        ffmpeg 的 tee 输出列表是启动参数，运行中不能追加 slave，所以这里
        只能「改状态 + 热重启采集进程」：
        * 本地输出目录、分段模板（``cam_%Y%m%d_%H%M%S.ts``）完全不变，
          重启后继续写同一个目录，归档/索引逻辑不用改；
        * 代价是重启期间有约 1-3 秒的本地录制断点（相机需要重新打开），
          断点处会多出一个分段文件；
        * 设备被其他程序占用等情况下重启可能失败，此时会进入既有重连
          循环，不会让录制永久停掉。

        返回 True 表示状态已切换（重启是异步的）；False 表示请求无效
        （要开推流但凭证/口令不全）。无效请求只记录错误状态，不抛异常。
        """
        enabled = bool(enabled)
        if enabled and not self._can_push():
            return False
        if enabled == self.push_enabled:
            # 状态没变，但推流曾经失败过（例如断网重连失败）也允许重试一次
            if not (enabled and self._push_error):
                return True
        self._push_enabled = enabled
        self._push_error = ""
        if enabled:
            assert self._cred is not None
            self._push_url = self._cred.srt_publish_url(self._camcode)
        else:
            self._push_url = ""
        reason = "开启推流" if enabled else "关闭推流"
        th = self._thread
        if th is None or not th.is_alive():
            # 没在录制：只记状态，下次 start() 按此生效，不要凭空拉一个进程
            self.on_log(f"[recorder] {reason}（当前未录制，下次开始时生效）")
            return True
        self._push_gen += 1          # 让 _run_loop 收尾后按新配置重起
        self.on_log(f"[recorder] {reason}：本地录制继续，重启采集进程")
        self._restart_for_reload()
        return True

    def stop_push(self) -> bool:
        """等价于 ``set_push(False)``：只停推流，本地录制继续。"""
        return self.set_push(False)

    def _can_push(self) -> bool:
        """开推流前校验 cred / camcode / 加密口令是否齐全。"""
        cred = self._cred
        missing = []
        if cred is None:
            missing.append("ServerKey")
        if not self._camcode:
            missing.append("CamCode")
        if cred is not None and not cred.srt_pub_pass:
            missing.append("SRT 加密口令")
        if missing:
            self._push_error = "缺少" + "、".join(missing)
            self.on_log(f"[recorder] 无法开启推流：{self._push_error}")
            self._set_state(self._state, f"推流不可用（{self._push_error}）")
            return False
        return True

    def _restart_for_reload(self) -> None:
        """让正在跑的 ffmpeg 退出，由 _run_loop 用新的 build_cmd 重起。

        正常发 ``q`` 收尾（写 footer、释放相机）；3 秒没走完就 kill，
        因为用户点「开推流」在等画面，不能让旧进程拖住。
        这个等待放在后台线程里：set_push() 可能从 GUI 主线程调用，
        绝不能在主线程上同步等 3 秒。
        """
        threading.Thread(target=self._restart_for_reload_blocking,
                         daemon=True, name="RecorderReload").start()

    def _restart_for_reload_blocking(self) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            return
        try:
            if proc.stdin is not None:
                proc.stdin.write(b"q")
                proc.stdin.flush()
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                pass

    def stop(self, timeout: float = 6.0) -> None:
        self._stop.set()
        # start() 之后立刻 stop() 时，守护线程可能还没 Popen 完，_proc 是
        # None。这时若不等等就返回，进程稍后起来却收不到 q，读线程会一直
        # 卡在 readline 上 —— 关窗卡住，还留下孤儿 ffmpeg 攥着摄像头。
        deadline = time.time() + 1.5
        while time.time() < deadline:
            with self._lock:
                if self._proc is not None:
                    break
            th = self._thread
            if th is None or not th.is_alive():
                break
            time.sleep(0.05)
        with self._lock:
            proc = self._proc
        if proc and proc.poll() is None:
            try:
                # 先礼后兵：q 让 ffmpeg 正常收尾写 footer
                proc.stdin and proc.stdin.write(b"q")
                proc.stdin and proc.stdin.flush()
            except Exception:
                pass
            # 实测 ffmpeg 收到 q 后要 2.8s 才真正退出（两路编码 + tee
            # 都要 flush），给 4s：让它自己走完，设备才会被正常释放；
            # 提前 kill 会在注册表里留下「还在用相机」的陈旧记录。
            try:
                proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                proc.kill()
                # kill 之后必须再 wait 一次把僵尸收掉，否则句柄还挂着，
                # Windows 上摄像头会被这个"已死但未回收"的进程继续占着，
                # 表现为下次启动一直 Could not run graph。
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    pass
        if self._thread:
            self._thread.join(timeout=timeout)
        self._set_state("stopped", "已停止")

    def _run_loop(self) -> None:
        """守护循环：进程退出 → 指数退避重启。"""
        while not self._stop.is_set():
            try:
                ran_gen = self._spawn_once()
            except FileNotFoundError as exc:
                self._set_state("error", str(exc))
                return
            if self._stop.is_set():
                break
            # 这一轮跑着的时候推流开关被改过（set_push 会主动让旧进程收尾）：
            # 立刻按新配置重起，不走退避、不报「进程退出」。
            if ran_gen != self._push_gen:
                self.on_log("[recorder] 推流状态已切换，按新配置重启采集")
                continue
            # 正常退出（例如设备被抢占后 ffmpeg 立即退出）
            wait = self._backoff
            # 只查一次占用者：每轮都查注册表会拖慢重连节奏，日志也吵
            if not self._holder_logged:
                self._report_holder()
            self._set_state("reconnecting", f"{wait:.0f}s 后重连")
            self.on_log(f"[recorder] 进程退出，{wait:.0f}s 后重启")
            if self._stop.wait(wait):
                break
            self._backoff = min(self._backoff * 2, 30.0)

    def _report_holder(self) -> None:
        """查一次「谁占着摄像头」并写进日志。查不到也不影响重连。"""
        if self._holder_logged:
            return
        self._holder_logged = True
        # 自己的录制进程本来就开着相机，要排除掉，否则每次都「被 ffmpeg 占用」
        mine = set()
        try:
            p = self._proc
            if p is not None and p.poll() is None:
                mine.add(p.pid)
        except Exception:
            pass
        try:
            self.on_log("[camera] 摄像头" + camwho.describe(mine))
            self.on_log("[camera] " + camwho.hint(mine))
        except Exception as exc:      # 查占用者失败绝不能妨碍录制
            self.on_log(f"[camera] 无法检测占用者：{exc}")

    def _spawn_once(self) -> int:
        """跑一轮采集直到 ffmpeg 退出，返回本轮使用的推流代次。"""
        self._holder_logged = False
        # 记住本次采集用的推流代次：跑的过程中 set_push() 会 +1，
        # 读循环据此立刻停读旧进程，交给 _run_loop 按新配置重起。
        gen = self._push_gen
        cmd = self.build_cmd()
        shown = _mask(subprocess.list2cmdline(cmd))
        if len(shown) > 400:
            shown = shown[:400] + " …"
        self.on_log("[recorder] " + shown)
        creation = 0
        if os.name == "nt":
            creation = subprocess.CREATE_NO_WINDOW
        try:
            proc = subprocess.Popen(
                cmd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                creationflags=creation,
                bufsize=0,
            )
        except OSError as exc:
            self._set_state("error", f"启动 ffmpeg 失败：{exc}")
            raise
        with self._lock:
            self._proc = proc

        # stop() 可能正好抢在这里之前：它看到 _proc 还是 None 就跳过了
        # 发 q，所以这里必须补一次，否则这个 ffmpeg 会一直活着占摄像头。
        if self._stop.is_set():
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"q")
                    proc.stdin.flush()
            except Exception:
                pass

        started = time.time()
        tag = "（含推流）" if self._push_enabled else "（仅录制）"
        self._set_state("recording", "录制中" + tag)
        if self._push_enabled:
            # 把带宽账打进日志，方便和服务器实测出口（353 KB/s）对账
            self.on_log(
                f"[recorder] 上传 ≈ {self.upload_kbps} kbps"
                f"（视频 {self.opts.push_bitrate_k} + 音频 "
                f"{self.opts.push_audio_k if self.opts.has_audio else 0}）"
                f" ≈ {self.upload_kbps * 3600 / 8 / 1024:.0f} MB/时·人")

        # 读输出：解析成功标志 / 错误
        assert proc.stdout is not None
        for raw in iter(proc.stdout.readline, b""):
            if self._stop.is_set():
                break
            # 推流开关切换：别再读旧进程的输出，直接收尾换新的
            if self._push_gen != gen:
                break
            line = _ANSI.sub("", raw.decode("utf-8", "replace")).rstrip()
            if not line:
                continue
            # ffmpeg 因为 -use_wallclock_as_timestamps + -copyts 会刷大量
            # "Non-monotonic DTS ... changing to ..." 警告——这是它自己校正时间戳的
            # 正常行为，出帧不受影响，但会把界面日志刷满，所以计数后丢弃。
            if _NOISE.search(line):
                self._noise += 1
                continue
            line = _mask(line)
            self.on_log(line)
            if "Could not run graph" in line or "I/O error" in line:
                self.on_log("[recorder] 检测到摄像头不可用")
                self._report_holder()
            if "frame=" in line and "time=" in line:
                # 正常出帧 → 重置退避
                self._backoff = 1.0
                if time.time() - started > 10:
                    self._set_state("recording", "录制中" + tag)
        if self._push_gen != gen and not self._stop.is_set():
            # 主动切换推流：让旧 ffmpeg 收尾（否则它会继续写着，新进程
            # 起来后两个进程抢同一个摄像头，必有一个 Could not run graph）
            try:
                if proc.stdin is not None:
                    proc.stdin.write(b"q")
                    proc.stdin.flush()
            except Exception:
                pass
        proc.wait()
        # 记录新增分段
        self._scan_new_segments()
        return gen

    def _scan_new_segments(self) -> None:
        d = Path(self.opts.out_dir)
        if not d.is_dir():
            return
        for p in sorted(d.glob("cam_*.ts")):
            if p.name not in self._seen_segments:
                self._seen_segments.add(p.name)
                self.on_segment(p)


# --------------------------------------------------------------------------- #
# 分段后处理：TS -> MP4 无损重封装
# --------------------------------------------------------------------------- #
EMPTY_TS_BYTES = 1024          # 小于这个字节数的 TS 视为没录到内容


@dataclass
class RemuxResult:
    """TS→MP4 的结果。三态必须分清楚，否则空片段会被当成"待重试的失败"。

    * ``ok``      —— 已产出 MP4（或此前就有的 MP4 复用），可做归档
    * ``skipped`` —— 无需归档：文件不存在、空片段（已清理）、或清理不掉但已放弃
    * ``failed``  —— 真失败（ffmpeg 报错、超时、输出为空），``reason`` 带原因
    """

    status: str
    mp4: Optional[Path] = None
    reason: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "ok"


def _last_error_line(stderr: bytes) -> str:
    """ffmpeg 用 -loglevel error，stderr 最后一行通常就是真正的错因。"""
    text = stderr.decode("utf-8", "replace") if stderr else ""
    for line in reversed([ln.strip() for ln in text.splitlines()]):
        if line:
            return _mask(line)[:300]
    return ""


def remux_to_mp4(ts_path: Path, delete_source: bool = False) -> RemuxResult:
    """把已关闭的 TS 分段重封装成 MP4（faststart）。

    返回值是三态 ``RemuxResult``：空/无效片段按 ``skipped`` 处理并清理，
    只有真失败才是 ``failed`` 且带 ffmpeg 的最后一行错误，便于定位原因。
    """
    ts_path = Path(ts_path)
    if not ts_path.is_file():
        return RemuxResult("skipped", reason="源文件已不存在")
    try:
        size = ts_path.stat().st_size
    except OSError as exc:
        return RemuxResult("skipped", reason=f"读取源文件失败：{exc}")

    # 空片段：录制刚开始就被中断留下的残渣。既转不了 MP4 也不该反复重试，
    # 直接删掉并记为跳过；删不掉（被占用）也只跳过，本次会话不再碰它。
    if size < EMPTY_TS_BYTES:
        try:
            ts_path.unlink()
            return RemuxResult("skipped", reason="空片段，已清理")
        except OSError as exc:
            return RemuxResult("skipped", reason=f"空片段，删除失败（{exc}），已放弃")

    mp4 = ts_path.with_suffix(".mp4")
    if mp4.exists() and mp4.stat().st_size > 0:
        if delete_source:
            try:
                ts_path.unlink()
            except OSError:
                pass
        return RemuxResult("ok", mp4)

    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    cmd = [ffmpeg(), "-hide_banner", "-loglevel", "error", "-y",
           "-i", str(ts_path), "-c", "copy", "-movflags", "+faststart",
           str(mp4)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=120,
                           creationflags=creation)
    except subprocess.TimeoutExpired:
        _drop_partial(mp4)
        return RemuxResult("failed", reason="ffmpeg 重封装超时（120 秒）")
    except OSError as exc:
        _drop_partial(mp4)
        return RemuxResult("failed", reason=f"启动 ffmpeg 失败：{exc}")

    if r.returncode != 0:
        _drop_partial(mp4)
        detail = _last_error_line(r.stderr)
        return RemuxResult(
            "failed",
            reason=f"ffmpeg 退出码 {r.returncode}" + (f"：{detail}" if detail else ""))
    if not mp4.is_file() or mp4.stat().st_size == 0:
        _drop_partial(mp4)
        detail = _last_error_line(r.stderr)
        return RemuxResult("failed", reason="未生成有效 MP4" + (f"：{detail}" if detail else ""))
    if delete_source:
        try:
            ts_path.unlink()
        except OSError:
            pass
    return RemuxResult("ok", mp4)


def _drop_partial(mp4: Path) -> None:
    """失败时清掉半成品 MP4，免得下次误判成"已有归档"。"""
    try:
        if mp4.exists():
            mp4.unlink()
    except OSError:
        pass


def probe_duration(path: Path) -> float:
    """用 ffprobe 读时长（秒），失败返回 0。"""
    creation = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    cmd = [ffprobe(), "-v", "error", "-show_entries", "format=duration",
           "-of", "default=nw=1:nk=1", str(path)]
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=30,
                           creationflags=creation)
        return float(r.stdout.decode().strip() or 0)
    except Exception:
        return 0.0