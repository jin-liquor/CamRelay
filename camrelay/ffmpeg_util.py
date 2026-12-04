"""定位 ffmpeg / ffprobe 可执行文件。"""
from __future__ import annotations

import os
import re
import shutil
import sys
from pathlib import Path

_CACHED: dict[str, str | None] = {}

_WINGET_GLOB = (
    Path(os.environ.get("LOCALAPPDATA", ""))
    / "Microsoft"
    / "WinGet"
    / "Packages"
)


def _app_dir() -> Path:
    """程序所在目录。

    打包成 exe 后 ``__file__`` 落在 PyInstaller 的临时解包目录里，用它拼路径
    会把日志/配置写到随时被清空的地方，所以优先用 ``sys.executable``。
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _candidates(name: str) -> list[Path]:
    out: list[Path] = []
    # 1) 环境变量显式指定
    env = os.environ.get(f"CAMRELAY_{name.upper()}")
    if env:
        out.append(Path(env))
    # 2) PyInstaller 打包后的内嵌目录（--add-binary 会把 ffmpeg 放到这里）
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        out.append(Path(meipass) / "bin" / f"{name}.exe")
        out.append(Path(meipass) / f"{name}.exe")
    # 3) 程序自带 bin 目录（源码运行 / 用户自己放一份）
    here = _app_dir()
    out.append(here / "bin" / f"{name}.exe")
    out.append(Path(__file__).resolve().parent.parent / "bin" / f"{name}.exe")
    # 3) PATH
    found = shutil.which(name)
    if found:
        out.append(Path(found))
    # 4) WinGet 安装目录
    if _WINGET_GLOB.is_dir():
        try:
            for pkg in _WINGET_GLOB.iterdir():
                if not pkg.name.lower().startswith("gyan.ffmpeg"):
                    continue
                for sub in pkg.iterdir():
                    exe = sub / "bin" / f"{name}.exe"
                    if exe.is_file():
                        out.append(exe)
        except OSError:
            pass
    # 5) 常见固定位置
    for base in (r"C:\ffmpeg\bin", r"C:\Program Files\ffmpeg\bin", r"D:\ffmpeg\bin"):
        out.append(Path(base) / f"{name}.exe")
    return out


def find(name: str = "ffmpeg") -> str:
    """返回可执行文件绝对路径，找不到则抛 FileNotFoundError。"""
    if name in _CACHED:
        hit = _CACHED[name]
        if hit:
            return hit
    for cand in _candidates(name):
        try:
            if cand.is_file():
                _CACHED[name] = str(cand)
                return str(cand)
        except OSError:
            continue
    _CACHED[name] = None
    raise FileNotFoundError(
        f"未找到 {name}.exe。请安装 FFmpeg，或把 {name}.exe 放到 CamRelay/bin/ 下，"
        f"或设置环境变量 CAMRELAY_{name.upper()} 指向它。"
    )


_VER_CACHE: dict[str, tuple[int, int]] = {}


def ffmpeg_version() -> tuple[int, int]:
    """返回 (主版本, 次版本)，取不到就当 (0, 0)。

    FFmpeg 9 把 ``-thread_queue_size`` 从「输入选项」改成了「muxer 选项」，
    写在输入前面会直接报
        Option thread_queue_size ... cannot be applied to input url ... 
        Error opening input files: Invalid argument
    所以拼命令行前要先知道版本。
    """
    if "v" in _VER_CACHE:
        return _VER_CACHE["v"]
    ver: tuple[int, int] = (0, 0)
    try:
        import re
        import subprocess
        out = subprocess.run(
            [ffmpeg(), "-hide_banner", "-version"],
            capture_output=True, text=True, timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ).stdout
        m = re.search(r"ffmpeg version n?(\d+)\.(\d+)", out)
        if m:
            ver = (int(m.group(1)), int(m.group(2)))
    except Exception:
        pass
    _VER_CACHE["v"] = ver
    return ver


def ffmpeg() -> str:
    return find("ffmpeg")


def ffprobe() -> str:
    return find("ffprobe")


# --------------------------------------------------------------------------- #
# 日志打码：命令行里带着 SRT 口令和账号密码，不能直接显示给用户看
#   passphrase=xxx                     SRT 加密口令
#   publish:live/xx:pub:password       SRT streamid 里的账号密码
#   rtsp://view:password@host          URL 内嵌凭证
_MASK_RULES = (
    (re.compile(r"(passphrase=)[^&\s\]]+"), r"\1***"),
    (re.compile(r"(:pub:|:view:)[^\s:\]&]+"), r"\1***"),
    (re.compile(r"(://[A-Za-z][A-Za-z0-9+.\-]*:)[^@/\s]+@"), r"\1***@"),
)


def _mask(text: str) -> str:
    """把命令行/日志里的口令与密码替换成 ***。"""
    for pat, rep in _MASK_RULES:
        text = pat.sub(rep, text)
    return text


# --------------------------------------------------------------------------- #
# 硬件解码自动探测
#
# 目标：换一台机器也不用改配置，能硬解就硬解，不能就安静地退回软解。
#
# 各家的后端不同：
#   d3d11va / dxva2  -> Windows 通用，Intel 核显、AMD、NVIDIA 大多都吃
#   cuda             -> 仅 NVIDIA
#   qsv              -> Intel 核显，但对驱动/像素格式挑剔，实测常失败
#   amf              -> 仅 AMD
# 所以不写死某一个，而是按"覆盖广 -> 专用"的顺序挨个试，第一个真的能
# 解出帧的才采用，其余情况一律软解。
_HW_CANDIDATES = ("d3d11va", "dxva2", "cuda", "amf", "qsv")
_HW_CACHE: dict[str, str | None] = {}
_HW_PENDING: set[str] = set()


def _decode_cpu_seconds(url: str, extra: list[str], seconds: float,
                        creation: int, rounds: int = 3) -> float | None:
    """多次采样取最小值，返回 ffmpeg 消耗的 CPU 秒数；跑不起来返回 None。

    为什么取最小值：单次测量的噪声非常大（实测同一配置能差 5 倍），
    启动抖动、磁盘缓存、调度都会干扰。取最小值等于测"最顺的时候有多省"，
    这才反映真实开销。能不能解 ≠ 更快，必须实测才有结论。
    """
    import subprocess as _sp
    import time as _time

    best: float | None = None
    for _ in range(max(1, rounds)):
        cmd = [ffmpeg(), "-hide_banner", "-loglevel", "error"] + extra + [
            "-rtsp_transport", "tcp", "-i", url, "-an", "-sn", "-dn",
            "-vf", "scale=640:360", "-f", "rawvideo", "-pix_fmt", "rgb24",
            "-s", "640x360", "-f", "null", "-",
        ]
        try:
            # stdout 必须丢掉：rawvideo 写到管道没人读会瞬间堵死。
            p = _sp.Popen(cmd, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                          creationflags=creation)
        except OSError:
            return None
        try:
            _time.sleep(2.0)                 # 连上并进稳定态
            if p.poll() is not None:
                continue
            start = _cpu_seconds(p.pid)
            t0 = _time.time()
            _time.sleep(seconds)
            if p.poll() is not None:
                continue
            used = _cpu_seconds(p.pid)
            dt = _time.time() - t0
            if start is None or used is None or dt <= 0:
                continue
            cost = used - start
            if best is None or cost < best:
                best = cost
        finally:
            try:
                p.kill(); p.wait(timeout=3)
            except Exception:
                pass
    return best


def _cpu_seconds(pid: int) -> float | None:
    """取进程累计 CPU 时间；拿不到返回 None（不引入 psutil 依赖）。"""
    try:
        import ctypes
        from ctypes import wintypes

        class FILETIME(ctypes.Structure):
            _fields_ = [("dwLowDateTime", wintypes.DWORD),
                        ("dwHighDateTime", wintypes.DWORD)]

        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, pid)   # QUERY_LIMITED_INFORMATION
        if not handle:
            return None
        try:
            creation_t, exit_t, kernel_t, user_t = (FILETIME(), FILETIME(),
                                                   FILETIME(), FILETIME())
            ok = k32.GetProcessTimes(handle, ctypes.byref(creation_t),
                                     ctypes.byref(exit_t),
                                     ctypes.byref(kernel_t),
                                     ctypes.byref(user_t))
            if not ok:
                return None
            def _to_sec(ft):
                return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 1e7
            return _to_sec(kernel_t) + _to_sec(user_t)
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return None


def detect_hwaccel_async(sample_url: str) -> None:
    """在后台线程里跑 detect_hwaccel()，不阻塞首帧。

    首次探测要做 A/B 实测（软解 vs 各硬解后端），要十几秒。放在起播路径上
    会让用户"点了等半天"，所以只预热缓存；真正用上要等下一次起播/重连。
    """
    if not sample_url or sample_url in _HW_CACHE:
        return
    if sample_url in _HW_PENDING:
        return
    _HW_PENDING.add(sample_url)

    def _work():
        try:
            detect_hwaccel(sample_url)
        finally:
            _HW_PENDING.discard(sample_url)

    import threading as _th
    _th.Thread(target=_work, daemon=True, name="HwAccelProbe").start()


def cached_hwaccel(sample_url: str) -> str:
    """只读缓存，绝不触发探测。返回后端名或空串。"""
    return _HW_CACHE.get(sample_url) or ""


def detect_hwaccel(sample_url: str, timeout: float = 20.0) -> str:
    """探测本机最划算的解码方式，返回硬件后端名；软解更划算则返回空串。

    判据有两条，缺一不可：
      1. 真的能解出帧（只看 `ffmpeg -hwaccels` 列表不够，那只是编译支持）；
      2. 实测 CPU 比软解更低。硬解不一定更快 —— 像 d3d11va 解出来的帧在
         显存里，还得 hwdownload 拉回内存再转 RGB，来回拷贝反而更贵。
    两项都通过才用硬解，否则安静地退回软解，绝不让"换台机器"变卡。
    """
    if sample_url in _HW_CACHE:
        return _HW_CACHE[sample_url] or ""

    if not sample_url:
        return ""

    import subprocess as _sp
    creation = getattr(_sp, "CREATE_NO_WINDOW", 0)

    baseline = _decode_cpu_seconds(sample_url, [], 2.5, creation, rounds=2)
    if baseline is None or baseline <= 0:
        _HW_CACHE[sample_url] = None
        return ""

    chosen = ""
    for backend in _HW_CANDIDATES:
        extra = ["-hwaccel", backend]
        if backend in ("d3d11va", "dxva2"):
            extra += ["-hwaccel_output_format", "nv12"]
        # 先用一次真实解码确认能出帧（避免后面误判成"更快"）
        probe = [ffmpeg(), "-hide_banner", "-loglevel", "error"] + extra + [
            "-rtsp_transport", "tcp", "-i", sample_url,
            "-an", "-frames:v", "20", "-f", "null", "-",
        ]
        try:
            r = _sp.run(probe, capture_output=True, timeout=timeout,
                        creationflags=creation)
        except (_sp.TimeoutExpired, OSError):
            continue
        if r.returncode != 0 or r.stderr.strip():
            continue

        costs = _decode_cpu_seconds(sample_url, extra, 2.5, creation, rounds=2)
        if costs is None:
            continue
        # 必须比软解明显更省（留 15% 余量，抵消测量抖动）
        if costs < baseline * 0.85:
            chosen = backend
            break

    _HW_CACHE[sample_url] = chosen or None
    return chosen
