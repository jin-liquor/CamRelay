"""定时规则编辑页（GitHub 卡片风格，跟随明暗主题）。"""
from __future__ import annotations

import datetime as _dt

from PyQt5.QtCore import Qt, QTime, pyqtSignal
from PyQt5.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QLineEdit,
    QPushButton, QListWidget, QCheckBox, QTimeEdit, QDoubleSpinBox,
    QSplitter, QMessageBox, QListWidgetItem,
)

from . import theme
from .scheduler import (
    ScheduleConfig, ScheduleRule, TimeWindow, WEEKDAY_NAMES,
    save_schedule,
)
from .widgets import Card


class SchedulePage(QWidget):
    """规则列表 + 规则编辑器。"""

    changed = pyqtSignal()

    def __init__(self, app):
        super().__init__()
        self.app = app
        self.cfg: ScheduleConfig = app.schedule
        self._editing: int = -1
        self._build()
        self._reload_list()

    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        lay = QVBoxLayout(self)
        lay.setContentsMargins(16, 14, 16, 12)
        lay.setSpacing(12)

        # --- 顶部：存储策略 ---
        keep = Card("存储策略", "录像保留与磁盘水位")
        self.sp_days = QDoubleSpinBox()
        self.sp_days.setRange(0.0, 365.0)
        self.sp_days.setDecimals(1)
        self.sp_days.setValue(self.cfg.keep_days)
        self.sp_days.setSuffix(" 天")
        self.sp_days.setToolTip("0 表示不自动删除。超期录像会在归档后被清理。")
        self.sp_free = QDoubleSpinBox()
        self.sp_free.setRange(0.5, 200.0)
        self.sp_free.setDecimals(1)
        self.sp_free.setValue(self.cfg.min_free_gb)
        self.sp_free.setSuffix(" GB")

        self.btn_save = QPushButton("保存设置")
        self.btn_save.setObjectName("primary")
        self.btn_save.clicked.connect(self._save_all)
        keep.head_widget(self.btn_save)

        row = QHBoxLayout()
        row.setSpacing(8)
        row.addWidget(QLabel("录像保留"))
        row.addWidget(self.sp_days)
        row.addSpacing(14)
        row.addWidget(QLabel("磁盘剩余低于"))
        row.addWidget(self.sp_free)
        row.addWidget(QLabel("时清理最旧录像"))
        row.addStretch(1)
        keep.body.addLayout(row)
        lay.addWidget(keep)

        # --- 主体：规则列表 + 编辑器 ---
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)

        left_card = Card("定时规则", "按顺序，先命中的生效")
        self.list = QListWidget()
        self.list.currentRowChanged.connect(self._on_select)
        self.list.setAlternatingRowColors(False)
        left_card.add(self.list)
        left_card.body.setStretch(left_card.body.count() - 1, 1)
        self.lb_empty = QLabel(
            "还没有规则。点下方「+ 新增」建一条，"
            "或在右侧编辑器里填好再点「应用到当前规则」。")
        self.lb_empty.setObjectName("subtle")
        self.lb_empty.setAlignment(Qt.AlignCenter)
        self.lb_empty.setWordWrap(True)
        left_card.add(self.lb_empty)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_add = QPushButton("+ 新增")
        self.btn_add.clicked.connect(self._add_rule)
        self.btn_del = QPushButton("删除")
        self.btn_del.clicked.connect(self._del_rule)
        self.btn_up = QPushButton("上移")
        self.btn_up.clicked.connect(lambda: self._move(-1))
        self.btn_down = QPushButton("下移")
        self.btn_down.clicked.connect(lambda: self._move(1))
        for b in (self.btn_add, self.btn_del, self.btn_up, self.btn_down):
            row.addWidget(b)
        row.addStretch(1)
        left_card.body.addLayout(row)

        self.editor_card = Card("规则内容", "")
        self._build_editor(self.editor_card)
        split.addWidget(left_card)
        split.addWidget(self.editor_card)
        split.setSizes([330, 700])
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        lay.addWidget(split, 1)

        self.lb_tip = QLabel(
            "规则说明：勾选星期几 + 时段即可循环执行；也可以直接填指定日期做一次性任务。\n"
            "跨零点时段（如 22:00-02:00）同样支持。规则为空时不会自动录制，只能手动点开始。"
        )
        self.lb_tip.setWordWrap(True)
        self.lb_tip.setObjectName("subtle")
        lay.addWidget(self.lb_tip)

    def _build_editor(self, card: Card) -> None:
        self.chk_enabled = QCheckBox("启用这条规则")
        self.chk_enabled.setChecked(True)
        card.add(self.chk_enabled)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(9)
        grid.setColumnStretch(1, 1)

        grid.addWidget(QLabel("名称"), 0, 0)
        self.ed_label = QLineEdit()
        self.ed_label.setPlaceholderText("如 工作日白天")
        grid.addWidget(self.ed_label, 0, 1)

        grid.addWidget(QLabel("星期"), 1, 0)
        wd = QHBoxLayout()
        wd.setSpacing(10)
        self.wd_checks: list[QCheckBox] = []
        for i, name in enumerate(WEEKDAY_NAMES):
            c = QCheckBox(name)
            self.wd_checks.append(c)
            wd.addWidget(c)
        wd.addStretch(1)
        grid.addLayout(wd, 1, 1)

        grid.addWidget(QLabel("时段"), 2, 0)
        tw = QHBoxLayout()
        tw.setSpacing(6)
        self.tm_start = QTimeEdit(QTime(9, 0))
        self.tm_start.setDisplayFormat("HH:mm")
        self.tm_end = QTimeEdit(QTime(18, 0))
        self.tm_end.setDisplayFormat("HH:mm")
        tw.addWidget(self.tm_start)
        tw.addWidget(QLabel("至"))
        tw.addWidget(self.tm_end)
        tw.addStretch(1)
        grid.addLayout(tw, 2, 1)

        grid.addWidget(QLabel("指定日期"), 3, 0)
        box = QVBoxLayout()
        box.setSpacing(3)
        self.ed_dates = QLineEdit()
        self.ed_dates.setPlaceholderText("留空=按星期循环；也可填 2026-12-25,2026-12-31")
        box.addWidget(self.ed_dates)
        self.lb_hint_d = QLabel("填了日期就忽略星期设置，做一次性任务")
        self.lb_hint_d.setObjectName("subtle")
        box.addWidget(self.lb_hint_d)
        grid.addLayout(box, 3, 1)

        card.body.addLayout(grid)

        self.chk_push = QCheckBox("该时段同时推流直播（取消勾选 = 只本地录制）")
        self.chk_push.setChecked(True)
        card.add(self.chk_push)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.btn_apply = QPushButton("应用到当前规则")
        self.btn_apply.setObjectName("primary")
        self.btn_apply.clicked.connect(self._apply_editor)
        row.addWidget(self.btn_apply)
        self.btn_now = QPushButton("现在是否命中？")
        self.btn_now.clicked.connect(self._check_now)
        row.addWidget(self.btn_now)
        row.addStretch(1)
        card.body.addLayout(row)

        self.lb_status = QLabel("")
        self.lb_status.setWordWrap(True)
        card.add(self.lb_status)
        card.body.addStretch(1)

        self.editor = card
        self._set_editor_enabled(False)

    # ------------------------------------------------------------------ #
    def refresh_colors(self) -> None:
        """主题切换后重刷硬编码颜色。"""
        if not hasattr(self, "lb_status"):
            return
        txt = self.lb_status.text()
        if txt.startswith("√"):
            self.lb_status.setStyleSheet(f"color:{theme.color('success.fg')}")
        elif txt.startswith("▪"):
            self.lb_status.setStyleSheet(f"color:{theme.color('fg.subtle')}")

    def _set_editor_enabled(self, on: bool) -> None:
        self.editor.setEnabled(on)

    def _reload_list(self) -> None:
        self.list.blockSignals(True)
        self.list.clear()
        for r in self.cfg.rules:
            mark = "√" if r.enabled else "×"
            it = QListWidgetItem(f"{mark}  {r.describe()}")
            if not r.enabled:
                it.setForeground(Qt.gray)
            self.list.addItem(it)
        self.list.blockSignals(False)
        if self.cfg.rules:
            self.list.setCurrentRow(0)
            self.lb_empty.setVisible(False)
        else:
            self._editing = -1
            self._set_editor_enabled(False)
            self.lb_empty.setVisible(True)

    def _on_select(self, row: int) -> None:
        if row < 0 or row >= len(self.cfg.rules):
            self._editing = -1
            self._set_editor_enabled(False)
            return
        self._editing = row
        self._set_editor_enabled(True)
        self._load_into_editor(self.cfg.rules[row])

    def _load_into_editor(self, r: ScheduleRule) -> None:
        self.chk_enabled.setChecked(r.enabled)
        self.ed_label.setText(r.label)
        for i, c in enumerate(self.wd_checks):
            c.setChecked(i in r.weekdays)
        w = r.windows[0] if r.windows else TimeWindow()
        self.tm_start.setTime(QTime(*[int(x) for x in w.start.split(":")]))
        self.tm_end.setTime(QTime(*[int(x) for x in w.end.split(":")]))
        self.ed_dates.setText(",".join(r.dates))
        self.chk_push.setChecked(r.push)
        self.lb_status.setText("")

    def _apply_editor(self) -> None:
        if self._editing < 0:
            return
        r = self.cfg.rules[self._editing]
        r.enabled = self.chk_enabled.isChecked()
        r.label = self.ed_label.text().strip()
        r.weekdays = [i for i, c in enumerate(self.wd_checks) if c.isChecked()]
        r.windows = [TimeWindow(self.tm_start.time().toString("HH:mm"),
                                self.tm_end.time().toString("HH:mm"))]
        dates = [x.strip() for x in self.ed_dates.text().split(",") if x.strip()]
        for d in dates:
            try:
                _dt.date.fromisoformat(d)
            except ValueError:
                QMessageBox.warning(self, "日期格式错误",
                                    f"“{d}” 不是 YYYY-MM-DD 格式")
                return
        r.dates = dates
        r.push = self.chk_push.isChecked()
        if not r.dates and not r.weekdays:
            QMessageBox.warning(self, "规则不完整", "至少选中一个星期，或填写指定日期。")
            return
        self._reload_list()
        self._save_all()

    def _check_now(self) -> None:
        now = _dt.datetime.now()
        rec, push, desc = self.cfg.should_record_at(now)
        if rec:
            self.lb_status.setText(
                f"√ {now.strftime('%Y-%m-%d %H:%M')} 命中：{desc}"
                f"（{'录像+推流' if push else '仅本地录像'}）")
            self.lb_status.setStyleSheet(f"color:{theme.color('success.fg')}")
        else:
            self.lb_status.setText(f"▪ {now.strftime('%Y-%m-%d %H:%M')} 当前没有命中任何规则")
            self.lb_status.setStyleSheet(f"color:{theme.color('fg.subtle')}")

    # ------------------------------------------------------------------ #
    def _add_rule(self) -> None:
        r = ScheduleRule(label=f"规则{len(self.cfg.rules) + 1}")
        self.cfg.rules.append(r)
        self._reload_list()
        self.list.setCurrentRow(len(self.cfg.rules) - 1)
        self._save_all()

    def _del_rule(self) -> None:
        if self._editing < 0:
            return
        if QMessageBox.question(self, "删除规则", "确定删除这条规则？") != QMessageBox.Yes:
            return
        self.cfg.rules.pop(self._editing)
        self._reload_list()
        self._save_all()

    def _move(self, delta: int) -> None:
        i = self._editing
        j = i + delta
        if i < 0 or not (0 <= j < len(self.cfg.rules)):
            return
        self.cfg.rules[i], self.cfg.rules[j] = self.cfg.rules[j], self.cfg.rules[i]
        self._editing = j
        self._reload_list()
        self.list.setCurrentRow(j)
        self._save_all()

    def _save_all(self) -> None:
        self.cfg.keep_days = self.sp_days.value()
        self.cfg.min_free_gb = self.sp_free.value()
        try:
            save_schedule(self.app.schedule_path, self.cfg)
        except OSError as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.changed.emit()