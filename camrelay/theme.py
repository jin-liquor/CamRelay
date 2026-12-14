"""GitHub 风格主题：明 / 暗两套配色 + 全局 QSS。

设计原则（照 GitHub Primer 的语义色走）：
  canvas   —— 页面底色 / 卡片底色 / 输入框内凹底
  border   —— 分隔线，几乎只用这一种灰
  fg       —— 文字三级（default / muted / subtle）
  accent   —— 链接蓝，选中态与焦点框
  success / attention / danger —— 状态色，只用于状态，不用来装饰

主题切换只做两件事：换 QPalette（让原生对话框跟着变）+ 换全局 QSS。
自绘控件（VideoWidget）通过 register() 注册回调，切主题时自己 update()。
"""
from __future__ import annotations

import os
from pathlib import Path

from PyQt5.QtCore import Qt, QPointF, QRectF
from PyQt5.QtGui import (QColor, QIcon, QPainter, QPainterPath, QPalette,
                         QPen, QPixmap)
from PyQt5.QtWidgets import QApplication

# --------------------------------------------------------------------------- #
# 配色表
# --------------------------------------------------------------------------- #
DARK: dict[str, str] = {
    "canvas.default": "#0d1117",
    "canvas.subtle": "#161b22",
    "canvas.inset": "#010409",
    "canvas.overlay": "#1c2128",
    "border.default": "#30363d",
    "border.muted": "#21262d",
    "fg.default": "#e6edf3",
    "fg.muted": "#8b949e",
    "fg.subtle": "#6e7681",
    "accent.fg": "#58a6ff",
    "accent.emphasis": "#1f6feb",
    "accent.subtle": "#1f6feb26",
    "success.fg": "#3fb950",
    "success.bg": "#238636",
    "success.hover": "#2ea043",
    "attention.fg": "#d29922",
    "danger.fg": "#f85149",
    "danger.bg": "#da3633",
    "btn.bg": "#21262d",
    "btn.hover": "#30363d",
    "input.bg": "#0d1117",
    "video.bg": "#000000",
}

LIGHT: dict[str, str] = {
    "canvas.default": "#ffffff",
    "canvas.subtle": "#f6f8fa",
    "canvas.inset": "#f6f8fa",
    "canvas.overlay": "#ffffff",
    "border.default": "#d0d7de",
    "border.muted": "#d8dee4",
    "fg.default": "#1f2328",
    "fg.muted": "#656d76",
    "fg.subtle": "#8c959f",
    "accent.fg": "#0969da",
    "accent.emphasis": "#0969da",
    "accent.subtle": "#ddf4ff",
    "success.fg": "#1a7f37",
    "success.bg": "#1f883d",
    "success.hover": "#1a7f37",
    "attention.fg": "#9a6700",
    "danger.fg": "#cf222e",
    "danger.bg": "#cf222e",
    "btn.bg": "#f6f8fa",
    "btn.hover": "#eef1f4",
    "input.bg": "#ffffff",
    "video.bg": "#000000",
}

THEMES = {"dark": DARK, "light": LIGHT}
NAMES = {"dark": "暗色", "light": "亮色"}

_current = "dark"
_observers: list = []


# --------------------------------------------------------------------------- #
# 当前主题
# --------------------------------------------------------------------------- #
def current() -> str:
    return _current


def normalize(name: str | None) -> str:
    return name if name in THEMES else "dark"


def palette(name: str | None = None) -> dict[str, str]:
    return THEMES[normalize(name or _current)]


def color(key: str, default: str = "") -> str:
    """取当前主题里的颜色，取不到给兜底值。"""
    return palette().get(key, default or "#888888")


def register(fn) -> None:
    """注册「换主题时请刷新」的回调（自绘控件用）。"""
    if fn not in _observers:
        _observers.append(fn)


def _notify() -> None:
    for fn in list(_observers):
        try:
            fn()
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------- #
# 资源小图标（勾 / 下拉箭头），运行时画出来写到配置目录，QSS 里用 url() 引
# --------------------------------------------------------------------------- #
def _asset_dir() -> Path:
    base = os.environ.get("APPDATA") or str(Path.home())
    d = Path(base) / "CamRelay" / "theme"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        d = Path(os.environ.get("TEMP", ".")) / "CamRelayTheme"
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
    return d


def _save(pm: QPixmap, path: Path) -> str:
    try:
        pm.save(str(path), "PNG")
        return str(path).replace("\\", "/")
    except Exception:  # noqa: BLE001
        return ""


def _check_icon(tag: str, fg: str) -> str:
    """14x14 的对勾（2 倍缩放，高分屏下不糊）。"""
    s = 28
    pm = QPixmap(s, s)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(fg))
    pen.setWidth(3)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.drawPolyline(
        [  # 手画 √，比字体渲染稳
            _pt(6, 15), _pt(12, 21), _pt(22, 7),
        ]
    )
    p.end()
    return _save(pm, _asset_dir() / f"check-{tag}.png")


def _arrow_icon(tag: str, fg: str) -> str:
    """10x10 的下拉箭头（2 倍缩放）。"""
    s = 20
    pm = QPixmap(s, s)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    pen = QPen(QColor(fg))
    pen.setWidth(2)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)
    p.drawPolyline([_pt(5, 8), _pt(10, 13), _pt(15, 8)])
    p.end()
    return _save(pm, _asset_dir() / f"arrow-{tag}.png")


def _pt(x: int, y: int):
    from PyQt5.QtCore import QPoint
    return QPoint(x, y)


# --------------------------------------------------------------------------- #
# QPalette —— 只为让原生 QMessageBox / QFileDialog 不刺眼
# --------------------------------------------------------------------------- #
def _build_palette(c: dict[str, str]) -> QPalette:
    p = QPalette()
    p.setColor(QPalette.Window, QColor(c["canvas.default"]))
    p.setColor(QPalette.WindowText, QColor(c["fg.default"]))
    p.setColor(QPalette.Base, QColor(c["input.bg"]))
    p.setColor(QPalette.AlternateBase, QColor(c["canvas.subtle"]))
    p.setColor(QPalette.ToolTipBase, QColor(c["canvas.overlay"]))
    p.setColor(QPalette.ToolTipText, QColor(c["fg.default"]))
    p.setColor(QPalette.Text, QColor(c["fg.default"]))
    p.setColor(QPalette.Button, QColor(c["btn.bg"]))
    p.setColor(QPalette.ButtonText, QColor(c["fg.default"]))
    p.setColor(QPalette.BrightText, QColor(c["danger.fg"]))
    p.setColor(QPalette.Link, QColor(c["accent.fg"]))
    p.setColor(QPalette.Highlight, QColor(c["accent.emphasis"]))
    p.setColor(QPalette.HighlightedText, QColor("#ffffff"))
    p.setColor(QPalette.PlaceholderText, QColor(c["fg.subtle"]))
    for role in (QPalette.Text, QPalette.ButtonText, QPalette.WindowText):
        p.setColor(QPalette.Disabled, role, QColor(c["fg.subtle"]))
    return p


# --------------------------------------------------------------------------- #
# QSS
# --------------------------------------------------------------------------- #
def build_qss(c: dict[str, str], tag: str) -> str:
    check = _check_icon(tag, "#ffffff")
    arrow = _arrow_icon(tag, c["fg.muted"])
    arrow_hover = _arrow_icon(tag + "h", c["accent.fg"])
    return f"""
/* ---------- 基础 ---------- */
QWidget {{
    background: transparent;
    color: {c['fg.default']};
    font-size: 13px;
}}
QMainWindow, QWidget#root, QDialog {{ background: {c['canvas.default']}; }}
QLabel {{ background: transparent; }}
QLabel#title {{ font-size: 15px; font-weight: 600; color: {c['fg.default']}; }}
QLabel#brand {{ font-size: 15px; font-weight: 700; color: {c['fg.default']}; }}
QLabel#muted {{ color: {c['fg.muted']}; }}
QLabel#subtle {{ color: {c['fg.subtle']}; font-size: 12px; }}
QLabel#cardTitle {{ font-size: 13px; font-weight: 600; color: {c['fg.default']}; }}
QLabel#cardHint {{ font-size: 12px; color: {c['fg.muted']}; }}
QLabel#bigState {{ font-size: 19px; font-weight: 600; }}
QLabel#mono {{ font-family: Consolas, "Cascadia Mono", monospace; }}
QFrame#sepH {{ background: {c['border.muted']}; max-height: 1px; border: none; }}
QFrame#sepV {{ background: {c['border.muted']}; max-width: 1px; border: none; }}

/* ---------- 头部 / 侧栏 / 卡片 ---------- */
QFrame#header {{
    background: {c['canvas.subtle']};
    border-bottom: 1px solid {c['border.default']};
}}
QFrame#sidebar {{
    background: {c['canvas.subtle']};
    border-right: 1px solid {c['border.default']};
}}
QFrame#card {{
    background: {c['canvas.subtle']};
    border: 1px solid {c['border.default']};
    border-radius: 8px;
}}
QFrame#console {{
    background: {c['canvas.inset']};
    border-top: 1px solid {c['border.default']};
}}

/* ---------- 按钮 ---------- */
QPushButton {{
    background: {c['btn.bg']};
    color: {c['fg.default']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    padding: 6px 14px;
}}
QPushButton:hover {{ background: {c['btn.hover']}; }}
QPushButton:checked {{
    background: {c['accent.subtle']};
    color: {c['accent.fg']};
    border-color: {c['accent.fg']};
}}
QPushButton:pressed {{ background: {c['canvas.inset']}; }}
QPushButton#compact {{ padding: 4px 8px; }}
QTabWidget::pane {{
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    background: {c['canvas.default']};
    top: -1px;
}}
QTabBar::tab {{
    color: {c['fg.muted']};
    background: transparent;
    border: 1px solid transparent;
    border-bottom: 2px solid transparent;
    padding: 7px 12px;
    margin-right: 2px;
}}
QTabBar::tab:hover {{ color: {c['fg.default']}; background: {c['btn.hover']}; }}
QTabBar::tab:selected {{
    color: {c['fg.default']};
    border-bottom-color: {c['accent.fg']};
    font-weight: 600;
}}
QGroupBox {{
    color: {c['fg.default']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    margin-top: 10px;
    padding: 12px 8px 8px;
}}
QGroupBox::title {{ subcontrol-origin: margin; left: 10px; padding: 0 4px; }}
QPushButton:disabled {{
    color: {c['fg.subtle']};
    background: {c['canvas.subtle']};
    border-color: {c['border.muted']};
}}
QPushButton:focus {{ border-color: {c['accent.fg']}; outline: none; }}
QPushButton#primary {{
    background: {c['success.bg']};
    border: 1px solid rgba(240,240,240,0.12);
    color: #ffffff;
    font-weight: 600;
}}
QPushButton#primary:hover {{ background: {c['success.hover']}; }}
QPushButton#danger {{ color: {c['danger.fg']}; }}
QPushButton#danger:hover {{
    background: {c['danger.bg']};
    color: #ffffff;
    border-color: {c['danger.bg']};
}}
QPushButton#ghost {{
    background: transparent;
    border: 1px solid transparent;
    color: {c['accent.fg']};
    padding: 4px 8px;
}}
QPushButton#ghost:hover {{ background: {c['btn.hover']}; }}
QPushButton#nav {{
    background: transparent;
    border: 1px solid transparent;
    border-radius: 6px;
    color: {c['fg.muted']};
    text-align: left;
    padding: 8px 12px;
}}
QPushButton#nav:hover {{
    background: {c['btn.hover']};
    color: {c['fg.default']};
}}
QPushButton#nav:checked {{
    background: {c['accent.subtle']};
    border-left: 2px solid {c['accent.fg']};
    color: {c['fg.default']};
    font-weight: 600;
}}
QPushButton#big {{
    padding: 10px 18px;
    font-size: 14px;
    font-weight: 600;
}}

/* ---------- 输入控件 ---------- */
QLineEdit, QTextEdit, QPlainTextEdit, QSpinBox, QDoubleSpinBox,
QComboBox, QTimeEdit {{
    background: {c['input.bg']};
    color: {c['fg.default']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    padding: 5px 8px;
    selection-background-color: {c['accent.emphasis']};
    selection-color: #ffffff;
}}
QLineEdit:focus, QTextEdit:focus, QPlainTextEdit:focus, QSpinBox:focus,
QDoubleSpinBox:focus, QComboBox:focus, QTimeEdit:focus {{
    border-color: {c['accent.fg']};
}}
QLineEdit:disabled, QTextEdit:disabled, QSpinBox:disabled,
QDoubleSpinBox:disabled, QComboBox:disabled, QTimeEdit:disabled {{
    color: {c['fg.subtle']};
    background: {c['canvas.subtle']};
}}
QLineEdit[readOnly="true"] {{ color: {c['fg.muted']}; }}

QComboBox {{ padding-right: 22px; }}
QComboBox::drop-down {{ border: none; width: 22px; }}
QComboBox::down-arrow {{ image: url({arrow}); width: 10px; height: 10px; }}
QComboBox::down-arrow:hover {{ image: url({arrow_hover}); }}
QComboBox QAbstractItemView {{
    background: {c['canvas.overlay']};
    border: 1px solid {c['border.default']};
    selection-background-color: {c['accent.emphasis']};
    selection-color: #ffffff;
    outline: none;
    padding: 4px;
}}
QComboBox QAbstractItemView::item {{ padding: 5px 8px; border-radius: 4px; }}

QSpinBox::up-button, QSpinBox::down-button,
QDoubleSpinBox::up-button, QDoubleSpinBox::down-button {{
    width: 0px;
    border: none;
}}
QTimeEdit::up-button, QTimeEdit::down-button {{ width: 16px; }}

QFrame#numericField {{
    background: {c['input.bg']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    min-height: 30px;
}}
QFrame#numericField:focus-within {{ border-color: {c['accent.fg']}; }}
QPushButton#numericButton {{
    min-width: 28px;
    max-width: 34px;
    min-height: 28px;
    padding: 0;
    border: none;
    border-radius: 4px;
    background: transparent;
    color: {c['fg.muted']};
    font-size: 16px;
    font-weight: 600;
}}
QPushButton#numericButton:hover {{
    background: {c['btn.hover']};
    color: {c['fg.default']};
}}
QPushButton#numericButton:pressed {{ background: {c['accent.subtle']}; }}
QLineEdit#numericEdit {{
    border: none;
    border-radius: 0;
    padding: 4px 2px;
    background: transparent;
}}
QLabel#numericSuffix {{
    color: {c['fg.muted']};
    padding-right: 3px;
}}

QCheckBox, QRadioButton {{ spacing: 7px; background: transparent; }}
QCheckBox::indicator, QRadioButton::indicator {{
    width: 14px;
    height: 14px;
    border: 1px solid {c['border.default']};
    border-radius: 4px;
    background: {c['input.bg']};
}}
QRadioButton::indicator {{ border-radius: 7px; }}
QCheckBox::indicator:hover, QRadioButton::indicator:hover {{
    border-color: {c['accent.fg']};
}}
QCheckBox::indicator:checked {{
    background: {c['accent.emphasis']};
    border-color: {c['accent.emphasis']};
    image: url({check});
}}
QRadioButton::indicator:checked {{
    background: {c['accent.emphasis']};
    border: 4px solid {c['input.bg']};
}}

/* ---------- 列表 / 树 ---------- */
QListWidget, QTreeWidget, QTableWidget {{
    background: {c['input.bg']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    outline: none;
    padding: 4px;
}}
QListWidget::item {{
    padding: 7px 9px;
    border-radius: 4px;
    color: {c['fg.default']};
}}
QListWidget::item:hover {{ background: {c['btn.hover']}; }}
QListWidget::item:selected {{
    background: {c['accent.emphasis']};
    color: #ffffff;
}}

/* ---------- 滚动条 ---------- */
QScrollBar:vertical {{
    background: transparent;
    width: 10px;
    margin: 0;
}}
QScrollBar::handle:vertical {{
    background: {c['border.default']};
    border-radius: 5px;
    min-height: 28px;
}}
QScrollBar::handle:vertical:hover {{ background: {c['fg.subtle']}; }}
QScrollBar:horizontal {{
    background: transparent;
    height: 10px;
    margin: 0;
}}
QScrollBar::handle:horizontal {{
    background: {c['border.default']};
    border-radius: 5px;
    min-width: 28px;
}}
QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; width: 0; }}
QScrollBar::add-page, QScrollBar::sub-page {{ background: transparent; }}

/* ---------- 布局分隔 / 提示 ---------- */
QSplitter::handle {{ background: transparent; }}
QSplitter::handle:horizontal {{ width: 10px; }}
QSplitter::handle:vertical {{ height: 10px; }}
QToolTip {{
    background: {c['canvas.overlay']};
    color: {c['fg.default']};
    border: 1px solid {c['border.default']};
    padding: 4px 7px;
    border-radius: 6px;
}}
QMenu {{
    background: {c['canvas.overlay']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    padding: 4px;
}}
QMenu::item {{ padding: 5px 20px; border-radius: 4px; }}
QMenu::item:selected {{ background: {c['accent.emphasis']}; color: #ffffff; }}

/* ---------- 日志控制台 ---------- */
QTextEdit#console {{
    background: {c['canvas.inset']};
    border: none;
    border-radius: 0;
    padding: 6px 10px;
    color: {c['fg.muted']};
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12px;
}}
QTextEdit#log {{
    background: {c['canvas.inset']};
    border: 1px solid {c['border.default']};
    border-radius: 6px;
    font-family: Consolas, "Cascadia Mono", monospace;
    font-size: 12px;
    color: {c['fg.muted']};
}}
"""



# --------------------------------------------------------------------------- #
# 侧栏 / 按钮图标 —— 全部现画，不依赖字体里的小符号
# --------------------------------------------------------------------------- #
def _icon_canvas(size: int):
    pm = QPixmap(size, size)
    pm.fill(Qt.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    return pm, p


def _stroke(p: QPainter, fg: str, width: float = 2.0) -> None:
    pen = QPen(QColor(fg))
    pen.setWidthF(width)
    pen.setCapStyle(Qt.RoundCap)
    pen.setJoinStyle(Qt.RoundJoin)
    p.setPen(pen)


def _fill(p: QPainter, fg: str) -> None:
    p.setPen(Qt.NoPen)
    p.setBrush(QColor(fg))


def _icon_record(fg: str, S: int = 16) -> "QPixmap":
    """圆圈 + 实心点：录制。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _stroke(p, fg, 1.6 * k)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(2.2 * k, 2.2 * k, 11.6 * k, 11.6 * k))
    _fill(p, fg)
    p.drawEllipse(QRectF(5.6 * k, 5.6 * k, 4.8 * k, 4.8 * k))
    p.end()
    return pm


def _icon_play(fg: str, S: int = 16) -> "QPixmap":
    """三角播放键（带圆角）。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _fill(p, fg)
    path = QPainterPath()
    path.moveTo(4.4 * k, 3.0 * k)
    path.lineTo(12.6 * k, 8.0 * k)
    path.lineTo(4.4 * k, 13.0 * k)
    path.closeSubpath()
    p.drawPath(path)
    p.end()
    return pm


def _icon_clock(fg: str, S: int = 16) -> "QPixmap":
    """表盘：定时。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _stroke(p, fg, 1.6 * k)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(2.2 * k, 2.2 * k, 11.6 * k, 11.6 * k))
    p.drawLine(QPointF(8.0 * k, 4.9 * k), QPointF(8.0 * k, 8.3 * k))
    p.drawLine(QPointF(8.0 * k, 8.3 * k), QPointF(10.7 * k, 9.8 * k))
    p.end()
    return pm


def _icon_list(fg: str, S: int = 16) -> "QPixmap":
    """三行列表：录像文件。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _stroke(p, fg, 1.7 * k)
    for y in (4.2, 8.0, 11.8):
        p.drawLine(QPointF(5.6 * k, y * k), QPointF(12.4 * k, y * k))
    _fill(p, fg)
    for y in (4.2, 8.0, 11.8):
        p.drawEllipse(QRectF(2.6 * k, (y - 0.85) * k, 1.7 * k, 1.7 * k))
    p.end()
    return pm


def _icon_sun(fg: str, S: int = 16) -> "QPixmap":
    """太阳：切到亮色。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _stroke(p, fg, 1.5 * k)
    p.setBrush(Qt.NoBrush)
    p.drawEllipse(QRectF(5.8 * k, 5.8 * k, 4.4 * k, 4.4 * k))
    import math
    for i in range(8):
        a = math.pi / 4 * i
        p.drawLine(
            QPointF(8 * k + 4.6 * k * math.cos(a), 8 * k + 4.6 * k * math.sin(a)),
            QPointF(8 * k + 6.6 * k * math.cos(a), 8 * k + 6.6 * k * math.sin(a)))
    p.end()
    return pm


def _icon_moon(fg: str, S: int = 16) -> "QPixmap":
    """月牙：切到暗色。"""
    pm, p = _icon_canvas(S * 2)
    k = S * 2 / 16.0
    _fill(p, fg)
    outer = QPainterPath()
    outer.addEllipse(QRectF(3.0 * k, 2.4 * k, 10.0 * k, 10.0 * k))
    cut = QPainterPath()
    cut.addEllipse(QRectF(6.4 * k, 1.0 * k, 9.2 * k, 9.2 * k))
    p.drawPath(outer.subtracted(cut))
    p.end()
    return pm


_NAV_KINDS = ("record", "play", "clock", "list")


def nav_icon(index: int, key: str = "fg.muted"):
    """侧栏第 index 个图标（0..3），颜色跟随主题。"""
    from PyQt5.QtGui import QIcon
    kind = _NAV_KINDS[index % len(_NAV_KINDS)]
    fg = color(key)
    fn = {"record": _icon_record, "play": _icon_play,
          "clock": _icon_clock, "list": _icon_list}[kind]
    return QIcon(fn(fg))


def theme_icon(name: str, key: str = "fg.default"):
    """主题按钮图标：'sun' 或 'moon'。"""
    from PyQt5.QtGui import QIcon
    fg = color(key)
    return QIcon((_icon_sun if name == "sun" else _icon_moon)(fg))


# ---------------------------------------------------------------------------
# 原生标题栏
# ---------------------------------------------------------------------------
def _colorref(hex_str: str) -> int:
    """#RRGGBB -> Win32 COLORREF (0x00BBGGRR)。"""
    h = hex_str.lstrip("#")
    r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    return (b << 16) | (g << 8) | r


def apply_titlebar(widget) -> None:
    """把 Windows 标题栏刷成当前主题色。

    Win10 2004+ 用属性 20 打开「沉浸式深色」，Win11 还能用 35/36/34
    指定标题栏底色 / 文字色 / 边框色。老系统上这些调用会失败，静默忽略。
    """
    try:
        import ctypes

        hwnd = int(widget.winId())
        if not hwnd:
            return
        dwm = ctypes.windll.dwmapi
        dark = ctypes.c_int(1 if _current == "dark" else 0)
        for attr in (20, 19):          # 20 = 新属性号，19 = 老 Win10
            if dwm.DwmSetWindowAttribute(
                    hwnd, attr, ctypes.byref(dark), 4) == 0:
                break
        c = palette()
        for attr, key in ((35, "canvas.subtle"), (36, "fg.default"),
                          (34, "border.default")):
            val = ctypes.c_int(_colorref(c[key]))
            dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), 4)
    except Exception:  # noqa: BLE001 —— 非 Windows / 老系统，跳过
        pass


# --------------------------------------------------------------------------- #
# 应用主题
# --------------------------------------------------------------------------- #
def apply_theme(app: QApplication, name: str | None = None) -> str:
    """换主题；返回实际生效的主题名。"""
    global _current
    _current = normalize(name)
    c = palette()
    try:
        app.setStyle("Fusion")
    except Exception:  # noqa: BLE001
        pass
    app.setPalette(_build_palette(c))
    app.setStyleSheet(build_qss(c, _current))
    _notify()
    return _current
