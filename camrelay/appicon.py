"""运行时生成的窗口图标。

仓库里虽有 app.ico，但打包后它只被塞进 exe 资源，进程里拿不到文件；
为了「源码运行」和「打包运行」表现一致，这里用 QPainter 现画一套多尺寸图标
（深色圆角底 + 蓝色镜头 + 红点，和应用整体观感一致）。
"""
from __future__ import annotations

from PyQt5.QtCore import QPointF, QRectF, Qt
from PyQt5.QtGui import QColor, QIcon, QPainter, QPixmap

_SIZES = (16, 24, 32, 48, 64, 128, 256)


def _draw(size: int) -> QPixmap:
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    k = size / 256.0

    # 深色圆角底
    p.setPen(Qt.NoPen)
    p.setBrush(QColor("#1f2430"))
    p.drawRoundedRect(QRectF(8 * k, 8 * k, 240 * k, 240 * k), 56 * k, 56 * k)

    # 镜头外圈
    p.setBrush(QColor("#3a82be"))
    p.drawEllipse(QPointF(128 * k, 128 * k), 74 * k, 74 * k)

    # 镜头内圈（挖空成底色的环）
    p.setBrush(QColor("#12161c"))
    p.drawEllipse(QPointF(128 * k, 128 * k), 52 * k, 52 * k)

    # 高光
    p.setBrush(QColor(255, 255, 255, 70))
    p.drawEllipse(QPointF(104 * k, 104 * k), 22 * k, 22 * k)

    # 录制红点
    p.setBrush(QColor("#e5534b"))
    p.drawEllipse(QPointF(196 * k, 60 * k), 26 * k, 26 * k)

    p.end()
    return pm


def icon() -> QIcon:
    ic = QIcon()
    for s in _SIZES:
        ic.addPixmap(_draw(s))
    return ic
