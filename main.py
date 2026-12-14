"""CamRelay 入口。"""
from __future__ import annotations

import faulthandler
import os
import sys
import traceback
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QFont
from PyQt5.QtWidgets import QApplication, QMessageBox


def _log_dir() -> Path:
    """日志目录：优先 exe 同目录，不可写则退到 %LOCALAPPDATA%。

    打包成 exe 后 ``__file__`` 在 PyInstaller 临时解包目录里，程序退出就没了，
    往那里写日志等于没写。
    """
    cands = []
    if getattr(sys, "frozen", False):
        cands.append(Path(sys.executable).resolve().parent / "logs")
    cands.append(Path(__file__).resolve().parent / "logs")
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    cands.append(Path(base) / "CamRelay" / "logs")
    for d in cands:
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / ".w"
            probe.write_text("", encoding="utf-8")
            probe.unlink(missing_ok=True)
            return d
        except OSError:
            continue
    return Path(".")


def _enable_crash_log() -> None:
    """把 C 层崩溃也写进文件。

    Qt 的访问违例（0xC0000005）不是 Python 异常，try/except 与
    sys.excepthook 都抓不到，进程会毫无痕迹地消失。faulthandler 挂在
    解释器底层，能在进程死掉时把 Python 栈 dump 出来，至少能知道
    出事时主线程在干什么。
    """
    try:
        f = open(_log_dir() / "crash.log", "a", encoding="utf-8")
        faulthandler.enable(file=f, all_threads=True)
        # 保留引用，否则文件对象被 GC 会连带关掉 dump 目标
        globals()["_CRASH_LOG_FH"] = f
    except Exception:
        pass


def _saved_theme() -> str:
    """上次选的主题。读失败就当作暗色 —— 监控场景默认不刺眼。"""
    try:
        from camrelay.credentials import load_config
        name = str(load_config().extra.get("theme") or "")
        return name if name in ("dark", "light") else "dark"
    except Exception:
        return "dark"


def _apply_theme(app: QApplication) -> None:
    """GitHub 风格明/暗主题（见 camrelay/theme.py）。"""
    from camrelay import theme
    theme.apply_theme(app, _saved_theme())


def main() -> int:
    # 高 DPI
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)
    try:
        QApplication.setHighDpiScaleFactorRoundingPolicy(
            Qt.HighDpiScaleFactorRoundingPolicy.PassThrough)
    except (AttributeError, TypeError):
        pass

    app = QApplication(sys.argv)
    app.setApplicationName("CamRelay")
    # 关掉「最后一个窗口关了就退出」：勾了最小化到托盘时窗口是隐藏的，
    # 退出统一走托盘菜单，路径只有一条，不会出现"窗口没了进程还活着"。
    app.setQuitOnLastWindowClosed(False)
    app.setFont(QFont("Microsoft YaHei UI", 9))
    _apply_theme(app)
    # 窗口/任务栏图标：运行时现画，源码运行与打包运行一致
    try:
        from camrelay import appicon
        app.setWindowIcon(appicon.icon())
    except Exception:
        pass

    # 退出兜底：无论从哪条路退出，都把自己拉起的 ffmpeg 收掉，
    # 不然摄像头会被孤儿进程攥住。
    try:
        from camrelay import camwho
        app.aboutToQuit.connect(lambda: camwho.kill_our_ffmpeg())
    except Exception:
        pass

    # 上次若被强杀（Qt 崩溃 / 任务管理器结束），它拉起的 ffmpeg 会变成孤儿
    # 继续独占摄像头，导致这次一开录就「不断重连」。先收掉。
    try:
        from camrelay.cleanup import kill_stale_ffmpeg
        kill_stale_ffmpeg()
    except Exception:
        pass

    try:
        from camrelay.gui import MainWindow
        w = MainWindow()
        w.show()
        return app.exec_()
    except Exception:
        msg = traceback.format_exc()
        print(msg, file=sys.stderr)
        try:
            QMessageBox.critical(None, "CamRelay 启动失败", msg[-1500:])
        except Exception:
            pass
        return 1


if __name__ == "__main__":
    _enable_crash_log()
    sys.exit(main())
