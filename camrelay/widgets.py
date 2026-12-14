"""通用界面组件：GitHub 风格卡片与底部日志控制台。"""
from __future__ import annotations

import html
import time

from PyQt5.QtCore import QTime, Qt, pyqtSignal
from PyQt5.QtWidgets import (
    QFrame, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QTextEdit, QApplication,
    QLineEdit, QSizePolicy,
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


class NumericField(QFrame):
    """带减号/输入/加号的数值控件，失焦或回车时自动校正范围。"""

    valueChanged = pyqtSignal(object)

    def __init__(self, value=0, minimum=0, maximum=100, step=1,
                 suffix="", decimals=0, time_mode=False, parent=None):
        super().__init__(parent)
        self.setObjectName("numericField")
        self._minimum = minimum
        self._maximum = maximum
        self._step = step
        self._suffix = suffix
        self._decimals = decimals
        self._time_mode = time_mode
        self._value = minimum
        self._updating = False
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        root = QHBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        self.btn_minus = QPushButton("−")
        self.btn_minus.setObjectName("numericButton")
        self.btn_minus.setToolTip("减少")
        self.btn_minus.setAccessibleName("减少")
        self.btn_plus = QPushButton("+")
        self.btn_plus.setObjectName("numericButton")
        self.btn_plus.setToolTip("增加")
        self.btn_plus.setAccessibleName("增加")
        self.edit = QLineEdit()
        self.edit.setObjectName("numericEdit")
        self.edit.setAlignment(Qt.AlignCenter)
        self.edit.setMinimumWidth(56)
        self.edit.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.suffix_label = QLabel(suffix)
        self.suffix_label.setObjectName("numericSuffix")
        self.suffix_label.setAlignment(Qt.AlignVCenter | Qt.AlignLeft)
        root.addWidget(self.btn_minus)
        root.addWidget(self.edit, 1)
        root.addWidget(self.suffix_label)
        root.addWidget(self.btn_plus)
        self.btn_minus.clicked.connect(lambda: self._change(-1))
        self.btn_plus.clicked.connect(lambda: self._change(1))
        self.edit.editingFinished.connect(self._commit)
        if time_mode:
            self._value = 0
            self.setTime(value if isinstance(value, QTime) else QTime(0, 0))
        else:
            self.setValue(value)

    def setRange(self, minimum, maximum):
        self._minimum, self._maximum = minimum, maximum
        self._commit()

    def setSingleStep(self, step):
        self._step = step

    def setDecimals(self, decimals):
        self._decimals = max(0, int(decimals))
        self._commit()

    def setSuffix(self, suffix):
        self._suffix = str(suffix)
        self.suffix_label.setText(self._suffix)

    def value(self):
        return self._value

    def setValue(self, value):
        if self._time_mode:
            if isinstance(value, QTime):
                self.setTime(value)
            return
        try:
            value = float(value) if self._decimals else int(round(float(value)))
        except (TypeError, ValueError):
            value = self._minimum
        self._set_value(value)

    def _set_value(self, value, emit=True):
        value = max(self._minimum, min(self._maximum, value))
        if self._decimals:
            value = round(float(value), self._decimals)
        else:
            value = int(round(value))
        changed = value != self._value
        self._value = value
        self._render()
        if emit and changed:
            self.valueChanged.emit(value)

    def _render(self):
        if self._time_mode:
            total = int(self._value)
            self.edit.setText(f"{total // 60:02d}:{total % 60:02d}")
        elif self._decimals:
            self.edit.setText(f"{self._value:.{self._decimals}f}")
        else:
            self.edit.setText(str(self._value))

    def _change(self, direction):
        if self._time_mode:
            self._set_value(self._value + direction * self._step)
        else:
            self._set_value(self._value + direction * self._step)
        self.edit.selectAll()
        self.edit.setFocus()

    def _commit(self):
        if self._updating:
            return
        self._updating = True
        try:
            text = self.edit.text().strip()
            if self._time_mode:
                parts = text.split(":")
                if len(parts) == 2:
                    value = int(parts[0]) * 60 + int(parts[1])
                else:
                    value = self._value
            else:
                value = float(text) if self._decimals else int(text)
            self._set_value(value)
        except (TypeError, ValueError):
            self._render()
        finally:
            self._updating = False

    def setTime(self, value: QTime):
        if not self._time_mode:
            return
        total = value.hour() * 60 + value.minute()
        self._minimum, self._maximum = 0, 23 * 60 + 59
        self._set_value(total)

    def time(self) -> QTime:
        total = int(self._value)
        return QTime(total // 60, total % 60)


class TimeField(NumericField):
    """HH:mm 输入框，保留 QTimeEdit 的 setTime/time 对外用法。"""

    def __init__(self, value=None, parent=None):
        super().__init__(value or QTime(0, 0), minimum=0, maximum=1439,
                         step=15, time_mode=True, parent=parent)
        self.setDisplayFormat("HH:mm")

    def setDisplayFormat(self, _format):
        # 固定 HH:mm，保留调用兼容性。
        return None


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
