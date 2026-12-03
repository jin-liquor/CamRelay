"""视频显示控件：把 numpy RGB 帧画到 QWidget 上。"""
from __future__ import annotations

import numpy as np
from PyQt5.QtCore import Qt, QRect
from PyQt5.QtGui import QImage, QPainter, QColor, QFont
from PyQt5.QtWidgets import QWidget, QSizePolicy

from . import theme


class VideoWidget(QWidget):
    """按比例缩放绘制一帧 RGB 图像，黑边留白居中。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._img: QImage | None = None
        # QImage 用 arr.data 构造时**不拷贝像素**，只存指针。
        # 必须把 numpy 数组也留一份引用，否则数组被 GC 回收后
        # QImage 指向野内存，paintEvent 一画就段错误（踩过一次）。
        self._buf: np.ndarray | None = None
        self._placeholder = "未连接"
        self.setMinimumSize(320, 180)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.setAttribute(Qt.WA_OpaquePaintEvent, True)
        theme.register(self.update)          # 切主题时重画底色与占位文字

    def set_frame(self, arr: np.ndarray, w: int, h: int) -> None:
        # arr 是 rgb24，必须 contiguous，否则 QImage 会画歪
        if not arr.flags["C_CONTIGUOUS"]:
            arr = np.ascontiguousarray(arr)
        self._buf = arr                      # 保命引用，见 __init__ 注释
        self._img = QImage(arr.data, w, h, w * 3, QImage.Format_RGB888)
        self.update()

    def clear(self, text: str = "未连接") -> None:
        self._img = None
        self._buf = None
        self._placeholder = text
        self.update()

    def paintEvent(self, ev):
        p = QPainter(self)
        # 视频区永远是黑的（亮色主题下也不刺眼），只有占位文字跟主题走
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
