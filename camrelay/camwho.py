"""查「到底是谁占着摄像头」。

Windows 上 UVC 摄像头是独占设备，同一时刻只能被一个进程打开。
``ffmpeg`` 在这种情况下只会报一句 ``Could not run graph (sometimes
caused by a device already in use by other application)``，看不出对手是
谁，用户只能靠猜。这里给两种能落地的证据：

1. **系统相机使用记录**（最可靠的权威答案）
   Windows 把每个用过相机的应用记在注册表
   ``HKCU\\Software\\Microsoft\\Windows\\CurrentVersion\\
   CapabilityAccessManager\\ConsentStore\\webcam``
   下，每个子键有 ``LastUsedTimeStart`` / ``LastUsedTimeStop`` 两个
   FILETIME。**Stop 为 0 就说明这个应用现在正开着相机没放**。实测就靠
   这条抓到过「设置」的相机预览页（值一直是 0）。

2. **本程序自己拉起的 ffmpeg**
   上一次如果被强杀，孤儿 ffmpeg 会一直攥着设备不放 —— 这种最常见，
   而且只有进程表能看出来。

另外提供 ``holder_targets`` / ``release_blockers``：把占用者映射成
进程并结束掉。**只有在用户明确点「解除占用」时才调用**，平时一律只读，
免得误杀别人的相机。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone

WEB_CAM = "Software\\Microsoft\\Windows\\CurrentVersion\\CapabilityAccessManager\\ConsentStore\\webcam"

# 相机相关的常见进程，只用于排序/提示，不当作证据
_CAMERA_APPS = (
    "windowscamera.exe", "windows.immersivecontrolpanel", "obs64.exe",
    "obs32.exe", "zoom.exe", "teams.exe", "ms-teams.exe", "skype.exe",
    "discord.exe", "qq.exe", "wechat.exe", "wechatappex.exe",
    "youcam.exe", "manycam.exe", "gameviewer.exe",
)

_EPOCH = datetime(1601, 1, 1, tzinfo=timezone.utc)

# 本程序拉起的 ffmpeg 认领标记（统一小写比较）。
# 录制命令里必然带分段模板 cam_%Y%m%d，推流必然带 publish:live/，
# 所以这三条足够证明是本程序的孩子，不会误认别人的 ffmpeg。
_OUR_MARKERS = ("camrelay", "cam_%y%m%d", "publish:live/", "read:live/")


def _looks_ours(cmdline: str) -> bool:
    low = (cmdline or "").lower()
    return any(m in low for m in _OUR_MARKERS)


def _filetime(value: int) -> datetime | None:
    """FILETIME（100 纳秒，起点 1601-01-01Z）→ 本地时间。0 表示未发生。"""
    if not value:
        return None
    try:
        return (_EPOCH + timedelta(microseconds=value // 10)).astimezone()
    except (OverflowError, OSError, ValueError):
        return None


def _key_pairs(root, path: str):
    """枚举一个键下所有子键的 (名字, 句柄)，失败就返回空。"""
    import winreg
    out = []
    try:
        with winreg.OpenKey(root, path) as k:
            i = 0
            while True:
                try:
                    name = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                try:
                    sub = winreg.OpenKey(k, name)
                except OSError:
                    continue
                out.append((name, sub))
    except OSError:
        pass
    return out


def _read_times(k):
    import winreg
    vals = {}
    for name in ("LastUsedTimeStart", "LastUsedTimeStop"):
        try:
            v, _t = winreg.QueryValueEx(k, name)
            vals[name] = int(v)
        except OSError:
            vals[name] = 0
    return vals


def _pretty_name(key: str) -> str:
    """把注册表里的键名换成人话。

    NonPackaged 下是 exe 全路径用 ``#`` 代替反斜杠，例如
    ``C:#Users#<用户名>#AppData#Local#...\ffmpeg.exe``；打包应用是包族名。
    """
    name = key.replace("#", "\\")
    m = re.search(r"([^\\/]+\.exe)$", name, re.IGNORECASE)
    if m:
        return m.group(1)
    # 打包应用形如 Microsoft.WindowsCamera_8wekyb3d8bbwe
    if "_" in name:
        name = name.split("_")[0]
    return name.replace("windows.immersivecontrolpanel", "设置（相机预览）")


def _running_names() -> set[str]:
    """当前进程表里还活着的 exe 名字（小写）。用来识别注册表里的陈旧记录。"""
    names: set[str] = set()
    try:
        import psutil
    except Exception:
        return names
    for p in psutil.process_iter(["name"]):
        try:
            nm = (p.info.get("name") or "").lower()
            if nm:
                names.add(nm)
        except Exception:
            continue
    return names


def active_holders() -> list[dict]:
    """当前仍在占用摄像头的应用（按最近一次开始时间倒序）。"""
    if sys.platform != "win32":
        return []
    import winreg
    rows = []
    roots = [(winreg.HKEY_CURRENT_USER, WEB_CAM),
             (winreg.HKEY_CURRENT_USER, WEB_CAM + "\\NonPackaged")]
    for root, path in roots:
        for key, sub in _key_pairs(root, path):
            times = _read_times(sub)
            try:
                sub.Close()
            except OSError:
                pass
            start = _filetime(times.get("LastUsedTimeStart", 0))
            stop = times.get("LastUsedTimeStop", 0)
            # Stop 为 0 = 还没释放，就是它
            if stop == 0 and start is not None:
                rows.append({"name": _pretty_name(key),
                             "start": start, "active": True})
    # 进程已经被强杀时注册表里的 Stop 不会回写，会留下「还在用相机」的
    # 陈旧记录。按进程名核对一遍：进程没了就当它没占（打包应用没法核对，
    # 保留 alive=True 交给 describe 兜底）。
    running = _running_names()
    for r in rows:
        nm = r["name"].lower()
        if nm.startswith("设置"):
            # 「设置」的注册表键名是包名，进程表里叫 SystemSettings.exe
            r["alive"] = any(p in running for p in
                             ("systemsettings.exe", "applicationframehost.exe",
                              "windows.immersivecontrolpanel"))
        elif "_" in nm:
            r["alive"] = True          # 打包应用没法按名核对，保留
        else:
            r["alive"] = nm in running
    rows.sort(key=lambda r: (r["alive"], r["start"]), reverse=True)
    return rows


def our_ffmpeg(min_age_s: float = 0.0) -> list[dict]:
    """进程表里正在用 dshow 摄像头的 ffmpeg（含本程序上次留下的孤儿）。"""
    rows = []
    try:
        import psutil
    except Exception:
        return rows
    now = datetime.now().timestamp()
    for p in psutil.process_iter(["pid", "name", "cmdline", "create_time"]):
        try:
            name = (p.info.get("name") or "").lower()
            if not name.startswith("ffmpeg"):
                continue
            cmd = " ".join(p.info.get("cmdline") or []).lower()
            if "dshow" not in cmd or "video=" not in cmd:
                continue
            age = now - float(p.info.get("create_time") or now)
            if age < min_age_s:
                continue
            m = re.search(r"video=(.+?)(?:\s-|$)", cmd)
            rows.append({"pid": p.info["pid"],
                         "device": (m.group(1) if m else "").strip(),
                         "age": age,
                         "ours": _looks_ours(cmd)})
        except Exception:
            continue
    return rows


def _ago(sec: float) -> str:
    sec = max(0.0, sec)
    if sec < 60:
        return f"{sec:.0f} 秒"
    if sec < 3600:
        return f"{sec / 60:.0f} 分钟"
    return f"{sec / 3600:.1f} 小时"


def _others(ignore_pids=frozenset()) -> list[dict]:
    """不是本程序自己拉起的 ffmpeg（孤儿进程才算「别人」）。"""
    return [r for r in our_ffmpeg(min_age_s=2.0)
            if r["pid"] not in set(ignore_pids or ())]


def describe(ignore_pids=frozenset()) -> str:
    """一句话说清谁占着，直接进日志。查不到也给下一步怎么做。

    ``ignore_pids`` 传本程序当前录制进程的 PID —— 它自己正开着相机，
    不排除的话每次都会报「被 ffmpeg.exe 占用」，纯属自己吓自己。
    """
    ff = _others(ignore_pids)
    if ff:
        f = ff[0]
        return (f"被残留的 ffmpeg.exe（PID {f['pid']}，"
                f"{_ago(f['age'])}前启动）占用，结束它即可")
    holders = [h for h in active_holders() if h.get("alive", True)]
    if holders:
        h = holders[0]
        sec = (datetime.now().astimezone() - h["start"]).total_seconds()
        more = f"，另有 {len(holders) - 1} 个" if len(holders) > 1 else ""
        return (f"被「{h['name']}」占用（{h['start']:%H:%M:%S} 开始，"
                f"已 {_ago(sec)}未释放{more}）")
    stale = active_holders()
    if stale:
        return (f"系统记录里还挂着「{stale[0]['name']}」但进程已经退出"
                "（上次被强制结束留下的旧记录），实际没有占用，直接开始录制即可")
    return ("未查到正在使用摄像头的应用，可能是别的软件没释放句柄；"
            "拔插一次摄像头 USB 最有效")


def hint(ignore_pids=frozenset()) -> str:
    """跟着 describe 一起写日志的处理建议。"""
    if _others(ignore_pids):
        return ("本程序启动时会自动清理自己遗留的 ffmpeg；"
                "若还占着，请用任务管理器结束 ffmpeg.exe")
    if [h for h in active_holders() if h.get("alive", True)]:
        return ("关掉那个程序（Windows 相机 / 设置里的相机预览 / OBS 预览 / "
                "会议软件的视频）后会自动重连；不想等就点一次「停止」再「开始录制」")
    return "拔插摄像头，或先关掉所有可能用相机的程序"


def kill_our_ffmpeg(ignore_pids=frozenset()) -> list[int]:
    """结束**本程序自己**拉起的 ffmpeg。

    必须同时满足「dshow 开着摄像头」和「命令行带本程序的分段/推流标记」
    两条才算数 —— 只看 dshow 会把别人正在录的 ffmpeg 也杀掉。
    """
    killed = []
    try:
        import psutil
    except Exception:
        return killed
    for row in _others(ignore_pids):
        if not row.get("ours"):
            continue
        try:
            p = psutil.Process(row["pid"])
            p.kill()
            p.wait(timeout=3)
            killed.append(row["pid"])
        except Exception:
            continue
    return killed


def tasklist_snippet() -> str:
    """兜底：万一 psutil 不可用，用 tasklist 看一眼有没有 ffmpeg。"""
    if sys.platform != "win32":
        return ""
    try:
        out = subprocess.run(["tasklist", "/fi", "imagename eq ffmpeg.exe"],
                             capture_output=True, text=True, timeout=8,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return out.stdout.strip()
    except Exception:
        return ""

# --------------------------------------------------------------------------- #
# 主动释放：只结束「确定安全」的进程
# --------------------------------------------------------------------------- #
# 系统关键进程：不管注册表里怎么写，一律不碰（杀了会黑屏/掉登录/断网）
_PROTECTED = frozenset({
    "system", "system idle process", "registry", "smss.exe", "csrss.exe",
    "wininit.exe", "winlogon.exe", "services.exe", "lsass.exe", "lsaiso.exe",
    "svchost.exe", "dwm.exe", "explorer.exe", "sihost.exe", "ctfmon.exe",
    "taskhostw.exe", "fontdrvhost.exe", "searchhost.exe",
    "startmenuexperiencehost.exe", "shellexperiencehost.exe",
    "textinputhost.exe", "runtimebroker.exe", "audiodg.exe", "spoolsv.exe",
    "msmpeng.exe", "securityhealthservice.exe", "wudfhost.exe",
})

# 专用相机程序：结束它最多丢一段没保存的录像，默认允许勾选
_KNOWN_SAFE = frozenset({
    "windowscamera.exe", "camera.exe", "amcap.exe", "cameratest.exe",
    "obs64.exe", "obs32.exe", "youcam.exe", "manycam.exe",
    "systemsettings.exe", "applicationframehost.exe",
    "windows.immersivecontrolpanel",
})


def _proc_owner_ok(p) -> bool:
    """进程属于当前用户才算「能安全结束」。读不到属主的一律当系统进程。"""
    try:
        user = (p.username() or "").lower()
    except Exception:
        return False
    if not user:
        return False
    cur = (os.environ.get("USERNAME") or "").lower()
    if user in ("nt authority\\system", "nt authority\\local service",
                "nt authority\\network service"):
        return False
    return cur and user.split("\\")[-1] == cur


def holder_targets(ignore_pids=frozenset()) -> list[dict]:
    """把「谁占着摄像头」映射成候选进程，并标出它安不安全。

    返回每项：``{"pid", "name", "reason", "safe"}``。
    ``safe=True`` 只有两类：本程序自己遗留的 ffmpeg、专用相机程序；
    其他正在用相机的程序（QQ/微信/浏览器/会议软件…）一律 ``safe=False``
    —— 交给用户逐个确认，绝不自动结束。
    """
    ignore = {int(p) for p in (ignore_pids or ())}
    ignore.add(os.getpid())
    out: dict[int, dict] = {}

    for row in _others(ignore):
        if not row.get("ours"):
            # 别的程序拉起的 ffmpeg 一律不动，只报告
            continue
        out[row["pid"]] = {
            "pid": row["pid"], "name": "ffmpeg.exe", "safe": True,
            "reason": f"本程序遗留的 ffmpeg（{_ago(row['age'])}前启动，只占不进）",
        }

    holders = [h for h in active_holders() if h.get("alive", True)]
    if not holders:
        return list(out.values())
    names = {h["name"].lower() for h in holders}
    wants_settings = any(h["name"].startswith("设置") for h in holders)
    try:
        import psutil
    except Exception:
        return list(out.values())
    for p in psutil.process_iter(["pid", "name"]):
        try:
            pid = int(p.info["pid"])
            nm = (p.info.get("name") or "").lower()
            if not nm or pid in ignore or pid in out:
                continue
            if nm in _PROTECTED:
                continue
            hit = nm in names or (wants_settings and nm in _KNOWN_SAFE)
            if not hit:
                continue
            if not _proc_owner_ok(p):
                continue
            out[pid] = {
                "pid": pid, "name": nm,
                "safe": nm in _KNOWN_SAFE,
                "reason": ("正在使用摄像头"
                           if nm in _KNOWN_SAFE
                           else "正在使用摄像头（可能是你正在用的程序）"),
            }
        except Exception:
            continue
    return list(out.values())


def release_pids(pids, ignore_pids=frozenset(), timeout: float = 2.0) -> dict:
    """结束用户**明确勾选**的进程，逐个复核安全条件。

    复核不通过（系统关键进程、不是当前用户、进程已退出、是自己）的
    放进 ``skipped``，绝不硬来。
    """
    ignore = {int(p) for p in (ignore_pids or ())}
    ignore.add(os.getpid())
    killed: list[str] = []
    failed: list[str] = []
    skipped: list[str] = []
    try:
        import psutil
    except Exception:
        return {"killed": killed, "failed": failed,
                "skipped": [f"PID {p}" for p in pids]}
    for pid in pids:
        pid = int(pid)
        try:
            p = psutil.Process(pid)
            nm = (p.name() or "").lower()
        except Exception:
            skipped.append(f"PID {pid}（已退出）")
            continue
        label = f"{nm}({pid})"
        if pid in ignore:
            skipped.append(f"{label} 是本程序自己的进程")
            continue
        if nm in _PROTECTED:
            skipped.append(f"{label} 是系统进程")
            continue
        if not _proc_owner_ok(p):
            skipped.append(f"{label} 不属于当前用户")
            continue
        try:
            p.terminate()
            try:
                p.wait(timeout=timeout)
            except psutil.TimeoutExpired:      # type: ignore[attr-defined]
                p.kill()
                p.wait(timeout=timeout)
            killed.append(label)
        except Exception:
            failed.append(label)
    return {"killed": killed, "failed": failed, "skipped": skipped}
