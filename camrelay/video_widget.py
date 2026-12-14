"""视频显示控件：把 numpy RGB 帧画到 QWidget 上。"""
from __future__ import annotations

import numpy as np
from PyQt5.QtCore import Qt, QRect, pyqtSignal
from PyQt5.QtGui import QImage, QPainter, QColor, QFont
from PyQt5.QtWidgets import QDialog, QVBoxLayout, QWidget, QSizePolicy

from . import theme


class _FullscreenDialog(QDialog):
    """独立全屏镜像窗口，避免挪动业务布局中的原视频控件。"""

    def __init__(self, source: "VideoWidget"):
        super().__init__(None)
        self.source = source
        self.setWindowTitle("CamRelay 视频")
        self.setWindowFlags(Qt.Window | Qt.FramelessWindowHint)
        self.setStyleSheet("background: #000000;")
        self.video = VideoWidget(self)
        self.video.setMinimumSize(1, 1)
        self.video.fullscreenRequested.connect(self.close)
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(self.video)
        if source._img is None:
            self.video.clear(source._placeholder)
        else:
            self.video.set_frame(source._buf, source._img.width(), source._img.height())

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key_Escape, Qt.Key_F11):
            self.close()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        self.source._fullscreen_dialog = None
        super().closeEvent(event)


class VideoWidget(QWidget):
    """按比例缩放绘制一帧 RGB 图像，黑边留白居中。"""

    fullscreenRequested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img: QImage | None = None
        self._buf: np.ndarray | None = None
        self._placeholder = "未连接"
        self._fullscreen_dialog: _FullscreenDialog | None = None
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        self.setToolTip("双击视频进入全屏，按 Esc 退出")
        theme.register(self.update)

    def set_frame(self, arr: np.ndarray, w: int, h: int) -> None:
        if not arr.flags["C_CONTIGUOUS"]:
            arr = np.ascontiguousarray(arr)
        self._buf = arr
        self._img = QImage(arr.data, w, h, w * 3, QImage.Format_RGB888)
        self.update()
        dialog = self._fullscreen_dialog
        if dialog is not None:
            dialog.video.set_frame(arr, w, h)

    def clear(self, text: str = "未连接") -> None:
        self._img = None
        self._buf = None
        self._placeholder = text
        self.update()
        dialog = self._fullscreen_dialog
        if dialog is not None:
            dialog.video.clear(text)

    def show_fullscreen(self) -> None:
        if self._fullscreen_dialog is not None:
            self._fullscreen_dialog.activateWindow()
            return
        dialog = _FullscreenDialog(self)
        self._fullscreen_dialog = dialog
        screen = self.screen()
        if screen is None:
            screen = self.window().screen()
        geometry = screen.availableGeometry() if screen else None
        if geometry is not None:
            dialog.setGeometry(geometry)
        else:
            dialog.showMaximized()
        dialog.showFullScreen()
        dialog.video.setFocus(Qt.OtherFocusReason)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self.show_fullscreen()
            self.fullscreenRequested.emit()
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, ev):
        p = QPainter(self)
        p.fillRect(self.rect(), QColor(theme.color("video.bg", "#000000")))
        if self._img is None or self._img.isNull():
            p.setPen(QColor(theme.color("fg.subtle", "#8c959f")))
            f = QFont()
            f.setPointSize(13)
            p.setFont(f)
            p.drawText(self.rect(), Qt.AlignCenter, self._placeholder)
            return
        iw, ih = self._img.width(), self._img.height()
        scale = min(self.width() / iw, self.height() / ih)
        dw, dh = int(iw * scale), int(ih * scale)
        x = (self.width() - dw) // 2
        y = (self.height() - dh) // 2
        p.setRenderHint(QPainter.SmoothPixmapTransform, True)
        p.drawImage(QRect(x, y, dw, dh), self._img)
