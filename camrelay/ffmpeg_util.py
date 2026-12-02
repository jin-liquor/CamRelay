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
