"""通用界面组件：GitHub 风格卡片与底部日志控制台。"""
from __future__ import annotations

import html
import time

from PyQt5.QtWidgets import (
    QFrame, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTextEdit, QApplication,
)

from . import theme


class Card(QFrame):
    """GitHub 风格卡片：细边框 + 微底色 + 圆角，替代 QGroupBox。"""

    def __init__(self, title: str = "", hint: str = "", parent=None):
        super().__init__(parent)
        self.setObjectName("card")
        root = QVBoxLayout(self)
        root.setContentsMargins(14, 12, 14, 13)
        root.setSpacing(9)
        self.head: QHBoxLayout | None = None
        if title:
            head = QHBoxLayout()
            head.setSpacing(8)
            lab = QLabel(title)
            lab.setObjectName("cardTitle")
            head.addWidget(lab)
            if hint:
                h = QLabel(hint)
                h.setObjectName("cardHint")
                head.addWidget(h)
            head.addStretch(1)
            self.head = head
            root.addLayout(head)
        self.body = QVBoxLayout()
        self.body.setSpacing(8)
        root.addLayout(self.body)

    def add(self, w):
        self.body.addWidget(w)
        return w

    def row(self, *items) -> QHBoxLayout:
        lay = QHBoxLayout()
        lay.setSpacing(8)
        for it in items:
            if isinstance(it, int):
                lay.addStretch(it)
            else:
                lay.addWidget(it)
        self.body.addLayout(lay)
        return lay

    def head_widget(self, w):
        if self.head is not None:
            # Keep enough height for the shared button padding and border.
            if isinstance(w, QPushButton):
                w.setMinimumHeight(32)
            self.head.insertWidget(self.head.count() - 1, w)
        return w

    def head_dot(self, key: str = "fg.subtle") -> QLabel:
        dot = QLabel("●")
        dot.setStyleSheet(f"font-size:12px;color:{theme.color(key)}")
        if self.head is not None:
            self.head.insertWidget(0, dot)
        return dot


class Console(QFrame):
    """底部统一日志控制台：所有页面写到这里，带时间戳与来源标签。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("console")
        self._folded = False
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(0)

        head = QHBoxLayout()
        head.setContentsMargins(14, 4, 8, 4)
        head.setSpacing(5)
        self.lb_title = QLabel("运行日志")
        self.lb_title.setObjectName("subtle")
        head.addWidget(self.lb_title)
        head.addStretch(1)
        self.btn_copy = QPushButton("复制全部")
        self.btn_copy.setObjectName("ghost")
        head.addWidget(self.btn_copy)
        self.btn_clear = QPushButton("清空")
        self.btn_clear.setObjectName("ghost")
        head.addWidget(self.btn_clear)
        self.btn_fold = QPushButton("收起")
        self.btn_fold.setObjectName("ghost")
        head.addWidget(self.btn_fold)
        lay.addLayout(head)

        self.edit = QTextEdit()
        self.edit.setObjectName("console")
        self.edit.setReadOnly(True)
        self.edit.document().setMaximumBlockCount(1500)
        lay.addWidget(self.edit, 1)

        self.setMinimumHeight(100)
        self.setMaximumHeight(180)
        self.btn_clear.clicked.connect(self.edit.clear)
        self.btn_fold.clicked.connect(self.toggle_fold)
        self.btn_copy.clicked.connect(self._copy_all)

        self._tag_text = {"send": "录制", "view": "观看", "lib": "回放",
                          "sched": "定时", "app": "系统"}
        self._tag_color = {"send": "accent.fg", "view": "success.fg",
                           "sched": "attention.fg"}

    def append(self, tag: str, text: str) -> None:
        c = theme.palette()
        col = c.get(self._tag_color.get(tag, "fg.muted"), c["fg.muted"])
        stamp = time.strftime("%H:%M:%S")
        label = self._tag_text.get(tag, tag)
        self.edit.append(
            f'<span style="color:{c["fg.subtle"]}">{stamp}</span>&nbsp;'
            f'<span style="color:{col}">{label}</span>&nbsp;'
            f'<span style="color:{c["fg.muted"]}">{html.escape(text)}</span>')
        sb = self.edit.verticalScrollBar()
        sb.setValue(sb.maximum())

    def _copy_all(self) -> None:
        QApplication.clipboard().setText(self.edit.toPlainText())

    def toggle_fold(self) -> None:
        self._folded = not self._folded
        self.edit.setVisible(not self._folded)
        self.btn_fold.setText("展开" if self._folded else "收起")
        self.setMaximumHeight(34 if self._folded else 180)
        self.setMinimumHeight(34 if self._folded else 100)
