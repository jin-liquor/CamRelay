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


def _dark_palette(app: QApplication) -> None:
    """深色主题：看监控画面不刺眼，长时间挂着更舒服。"""
    from PyQt5.QtGui import QColor, QPalette
    app.setStyle("Fusion")
    p = QPalette()
    bg = QColor(30, 33, 38)
    base = QColor(24, 26, 30)
    txt = QColor(226, 230, 236)
    accent = QColor(58, 130, 190)
    p.setColor(QPalette.Window, bg)
    p.setColor(QPalette.WindowText, txt)
    p.setColor(QPalette.Base, base)
    p.setColor(QPalette.AlternateBase, QColor(38, 41, 47))
    p.setColor(QPalette.ToolTipBase, bg)
    p.setColor(QPalette.ToolTipText, txt)
    p.setColor(QPalette.Text, txt)
    p.setColor(QPalette.Button, QColor(45, 49, 56))
    p.setColor(QPalette.ButtonText, txt)
    p.setColor(QPalette.BrightText, QColor(255, 100, 100))
    p.setColor(QPalette.Highlight, accent)
    p.setColor(QPalette.HighlightedText, QColor(255, 255, 255))
    p.setColor(QPalette.Disabled, QPalette.Text, QColor(120, 126, 136))
    p.setColor(QPalette.Disabled, QPalette.ButtonText, QColor(120, 126, 136))
    app.setPalette(p)


def main() -> int:
    # 高 DPI
    QApplication.setAttribute(Qt.AA_EnableHighDpiScaling, True)
    QApplication.setAttribute(Qt.AA_UseHighDpiPixmaps, True)

    app = QApplication(sys.argv)
    app.setApplicationName("CamRelay")
    app.setFont(QFont("Microsoft YaHei UI", 9))
    _dark_palette(app)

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
