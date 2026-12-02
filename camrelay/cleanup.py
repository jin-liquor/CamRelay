"""启动自清理：收掉上一代进程留下的孤儿 ffmpeg。

为什么需要：
    Windows 的 UVC 摄像头是**独占**设备，同一时刻只能被一个进程打开。
    CamRelay 如果被强杀（Qt 层 0xC0000005、任务管理器结束进程、蓝屏重启前的
    强制退出），它已经拉起的 ffmpeg 子进程不会跟着死 —— 变成孤儿进程继续
    抓着摄像头不放。下次启动录制时 ffmpeg 就报：

        Could not run graph (sometimes caused by a device already in use)

    界面上表现为「不断重连，摄像头被占用」，怎么等都不会自己好。
    所以启动时必须主动把上一代的孤儿 ffmpeg 收掉。

怎么避免误杀：
    只杀命令行里带**我们自己的标记**的 ffmpeg，不去碰 OBS / QQ / 迅雷之类
    别人家的 ffmpeg。标记见 _MARKERS。
"""
from __future__ import annotations

from typing import List, Tuple

# 这些字符串只会出现在我们自己拼出来的 ffmpeg 命令行里：
#   cam_%Y%m%d        录制分段的文件名模板（recorder.py）
#   CamRelay          录制目录 / 程序自带路径
#   publish:live/     SRT 推流的 streamid（MediaMTX 固定格式）
#   read:live/        SRT 拉流的 streamid
#   dshow + 摄像头     录制输入
# 刻意不去匹配用户名/密码本身 —— 那是用户自己填的，事先不知道。
_MARKERS = (
    "cam_%Y%m%d",
    "CamRelay",
    "publish:live/",
    "read:live/",
    "-f dshow",
)


def _is_ours(cmdline: List[str]) -> bool:
    joined = " ".join(cmdline)
    return any(m in joined for m in _MARKERS)


def kill_stale_ffmpeg(verbose: bool = True) -> List[Tuple[int, str]]:
    """杀掉残留的 CamRelay ffmpeg 进程，返回 [(pid, 命令行摘要)]。"""
    killed: List[Tuple[int, str]] = []
    try:
        import psutil
    except Exception:
        return killed

    me = None
    try:
        import os
        me = os.getpid()
    except Exception:
        pass

    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            name = (proc.info.get("name") or "").lower()
            if not name.startswith("ffmpeg"):
                continue
            if proc.info["pid"] == me:
                continue
            cmd = proc.info.get("cmdline") or []
            if not _is_ours(cmd):
                continue           # 不是我们起的，别碰
            pid = proc.info["pid"]
            proc.kill()
            try:
                proc.wait(timeout=3)      # 必须等回收，否则句柄还挂着
            except Exception:
                pass
            killed.append((pid, " ".join(cmd)[:160]))
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception:
            continue

    if verbose and killed:
        for pid, cmd in killed:
            print(f"[cleanup] 收掉残留 ffmpeg pid={pid}: {cmd}", flush=True)
    return killed
