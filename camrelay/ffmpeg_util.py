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
#
# 2026-12-04 重大修正：**绝不在观看期间做 A/B 实测**
# --------------------------------------------------
# 旧实现 detect_hwaccel_async() 会在起播后在后台跑完整 A/B：
#   baseline 2 轮 × (2s 稳定 + 2.5s 采样) ≈ 9s，
#   再对 5 个后端各跑一次 probe(timeout 20s) + 2 轮采样 ≈ 每个 ~29s。
# 最坏路径 60 秒以上，而且**每次探测都新开一条 RTSP 连接**：
#   * 抢观看端的出口带宽与 CPU → 首次进房卡顿（用户反馈"首次卡、重进就好"）；
#   * 更严重：它会占用一个 maxReaders 名额，可能把真人观看者挤掉。
# 现在改成：起播路径上**零探测**，只用已落盘的静态结论。
# A/B 实测只在用户显式点「检测硬件解码」时跑（detect_hwaccel 保留该能力）。
# --------------------------------------------------------------------------- #
_HW_CANDIDATES = ("d3d11va", "dxva2", "cuda", "amf", "qsv")
# url -> 后端名（"" 表示软解）。进程内缓存，真正跨进程靠下面的持久化。
_HW_CACHE: dict[str, str | None] = {}
_HW_PENDING: set[str] = set()

# 持久化文件名（放在配置目录旁），内容是 {"key": ..., "backend": ...}
_HW_CACHE_FILE = "hwaccel.json"
# 只有「同一版 ffmpeg + 同一台机器」的结论才可复用：
# 换 ffmpeg 版本可能换了解码器实现，换机器（GPU 不同）结论直接失效。
_HW_CACHE_SCHEMA = 1
_hw_disk_lock = None


def _hw_disk_path() -> Path:
    """缓存落在用户配置目录；拿不到就落到程序目录。"""
    try:
        from .credentials import config_dir
        return config_dir() / _HW_CACHE_FILE
    except Exception:
        return _app_dir() / _HW_CACHE_FILE


def _hw_cache_key(sample_url: str) -> str:
    """缓存键 = ffmpeg 版本 + 协议 + 主机 + 路径。

    **绝不把整条 URL 写进文件**：SRT 的 streamid / RTSP URL 里都带账号密码
    和加密口令，落盘等于泄露。这里把 userinfo 和 query 全部剥掉，只留
    能区分"哪一路流"的部分（path 影响码率与分辨率，进而影响解码开销）。
    """
    major, minor = ffmpeg_version()
    probe = (sample_url or "").split("?", 1)[0]
    # 去掉 scheme://user:pass@ 里的 user:pass
    m = re.match(r"^([a-zA-Z][\w+.\-]*://)([^/@]*@)?(.*)$", probe)
    if m:
        probe = m.group(1) + m.group(3)
    return f"v{major}.{minor}|{probe}"


def _load_hw_cache() -> str | None:
    """读落盘结论；没有/损坏/版本不符都返回 None（= 未知，不是软解）。"""
    global _hw_disk_lock
    try:
        import json
        import threading
        if _hw_disk_lock is None:
            _hw_disk_lock = threading.Lock()
        path = _hw_disk_path()
        if not path.is_file():
            return None
        with _hw_disk_lock:
            data = json.loads(path.read_text("utf-8"))
        if not isinstance(data, dict) or data.get("schema") != _HW_CACHE_SCHEMA:
            return None
        if data.get("key") != _hw_cache_key(_last_sample_url or ""):
            return None
        backend = data.get("backend")
        return backend if isinstance(backend, str) else ""
    except Exception:
        return None


# 记录最近一次用于探测的 URL，供 _load_hw_cache 校验 key 用。
_last_sample_url: str = ""


def _save_hw_cache(sample_url: str, backend: str) -> None:
    global _hw_disk_lock
    try:
        import json
        import threading
        if _hw_disk_lock is None:
            _hw_disk_lock = threading.Lock()
        path = _hw_disk_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"schema": _HW_CACHE_SCHEMA, "key": _hw_cache_key(sample_url),
                   "backend": backend or ""}
        with _hw_disk_lock:
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), "utf-8")
            os.replace(tmp, path)
    except Exception:
        # 配置目录不可写时静默失败：下次启动会重新判定，不影响观看。
        pass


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
    """**已停用**：起播期间不再做硬件解码 A/B 实测。

    保留函数只为兼容旧调用点（player.py 仍会调它），行为改成：
    1. 先尝试读落盘结论（首次启动也能立刻拿到，不探测）；
    2. 读不到就**什么都不做** —— 本次用软解，等用户显式点「检测硬件解码」
       时再跑真正的 A/B（``detect_hwaccel``）。

    为什么不在这里跑后台探测（2026-12-04 修正）：
    探测要额外拉流。每个观看者本来就只该有 1 条连接，探测会开第 2 条，
    既抢带宽（首次进房卡顿的根因），又可能顶掉一个 maxReaders 名额把
    真人观看者挤下线。
    """
    if not sample_url or sample_url in _HW_CACHE:
        return
    global _last_sample_url
    _last_sample_url = sample_url
    disk = _load_hw_cache()
    if disk is not None:
        _HW_CACHE[sample_url] = disk or None


def cached_hwaccel(sample_url: str) -> str:
    """只读缓存，绝不触发探测。返回后端名或空串。

    顺序：进程内缓存 → 落盘结论（解决了"重启后第一路又卡一遍"）。
    """
    if sample_url in _HW_CACHE:
        return _HW_CACHE[sample_url] or ""
    global _last_sample_url
    _last_sample_url = sample_url
    disk = _load_hw_cache()
    if disk is not None:
        _HW_CACHE[sample_url] = disk or None
        return disk or ""
    return ""


def detect_hwaccel(sample_url: str, timeout: float = 20.0) -> str:
    """探测本机最划算的解码方式，返回硬件后端名；软解更划算则返回空串。

    **只在用户显式要求时调用**（例如界面上的「检测硬件解码」按钮）。
    正常观看路径绝不调用它 —— 它要额外拉好几路流，会抢带宽并占用
    maxReaders 名额，详见文件顶部说明。

    判据有两条，缺一不可：
      1. 真的能解出帧（只看 `ffmpeg -hwaccels` 列表不够，那只是编译支持）；
      2. 实测 CPU 比软解更低。硬解不一定更快 —— 像 d3d11va 解出来的帧在
         显存里，还得 hwdownload 拉回内存再转 RGB，来回拷贝反而更贵。
    """
    if sample_url in _HW_CACHE and _HW_CACHE[sample_url] is not None:
        return _HW_CACHE[sample_url] or ""

    if not sample_url:
        return ""

    global _last_sample_url
    _last_sample_url = sample_url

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
    # 落盘：下次启动（含重启程序）直接复用，不再探测
    _save_hw_cache(sample_url, chosen)
    return chosen
