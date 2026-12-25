"""荔园小巴同款浅色主题。QSS、Qt 调色板、文字和图标共用同一组语义色。"""

from functools import cache
from pathlib import Path
from string import Template

import qtawesome as qta
from PySide6.QtCore import QDir, QRect, QSize, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QImageReader,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPalette,
    QPixmap,
)
from PySide6.QtWidgets import QLabel, QWidget

HERE = Path(__file__).parent
COLORS = {
    "ink": "#242125",
    "canvas": "#faf9f9",
    "rail": "#fcfbfb",
    "scroll": "#d7cdd0",
    "focus": "#b48194",
    "surface": "#ffffff",
    "subtle": "#f3eeef",
    "accent": "#913956",
    "hover": "#713148",
    "soft": "#f2e8ec",
    "selection": "#e8d8df",
    "muted": "#6b5d63",
    "placeholder": "#74666c",
    "line": "#e5dde0",
    "control": "#95858b",
    "secondary": "#7a6d73",
    "warning": "#806044",
    "danger": "#984a36",
    "danger_hover": "#7a3829",
    "danger_surface": "#f6ede8",
    "favorite": "#80651e",
    "guide": "#f3ecd9",
    "shadow": "#3f2530",
    "reverse": "#3b6475",
}

INK = COLORS["ink"]
ACCENT = COLORS["accent"]
MUTED = COLORS["muted"]
DANGER = COLORS["danger"]
HEADER_HEIGHT = 64
CHAT_FONT_PX = 14


def shortcut(key: str) -> str:
    return QKeySequence("Ctrl+" + key).toString(QKeySequence.SequenceFormat.NativeText)


@cache
def school_icon() -> QIcon:
    # 深圳大学「深大标识」原图，https://www.szu.edu.cn/xxgk/sdbs.htm
    # 在 900 × 620 的标识说明图中只显示校徽区域，保留原色、比例和透明度。
    reader = QImageReader(str(HERE / "szu-identity.png"))
    reader.setClipRect(QRect(278, 113, 300, 300))
    seal = reader.read()
    if seal.isNull():
        raise RuntimeError("无法读取深圳大学校徽")
    # 圆形头像框，避免暖白聊天背景上露出标识说明页的白色四角。
    frame = QPixmap(seal.size())
    frame.fill(Qt.GlobalColor.transparent)
    circle = QPainterPath()
    circle.addEllipse(seal.rect())
    with QPainter(frame) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipPath(circle)
        painter.drawImage(0, 0, seal)
    return QIcon(frame)


def school_badge(size: int) -> QLabel:
    badge = QLabel()
    badge.setAccessibleName("深圳大学校徽")
    badge.setFixedSize(size, size)
    badge.setPixmap(school_icon().pixmap(QSize(size, size), badge.devicePixelRatioF()))
    return badge


def apply_theme(window: QWidget):
    """只作用于本窗口及其子控件，保留内嵌校方网页自己的样式。"""
    palette = window.palette()
    role = QPalette.ColorRole
    for key, color in {
        role.Window: "canvas",
        role.Base: "surface",
        role.AlternateBase: "subtle",
        role.Button: "surface",
        role.WindowText: "ink",
        role.ButtonText: "ink",
        role.Text: "ink",
        role.PlaceholderText: "placeholder",
        role.Highlight: "selection",
        role.HighlightedText: "ink",
        role.Accent: "accent",
        role.Link: "accent",
        role.LinkVisited: "hover",
    }.items():
        palette.setColor(key, QColor(COLORS[color]))
    for key in (role.Text, role.WindowText, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(COLORS["secondary"]))
    window.setPalette(palette)
    sheet = Template((HERE / "style.qss").read_text(encoding="utf-8"))
    styles = sheet.substitute(COLORS, chatFont=f"{CHAT_FONT_PX}px")
    # 资源路径交给 Qt 解析，避免 Windows 盘符、空格或括号破坏 QSS 的 url()。
    QDir.setSearchPaths("campus", [str(HERE.resolve())])
    window.setStyleSheet(styles)


def icon(name: str, color: str = MUTED):
    return qta.icon("ph." + name, color=color, color_disabled=COLORS["control"])


def label(text: str, size=14, color=INK, *, bold=False, role=None):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    font = item.font()
    font.setPixelSize(size)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    item.setFont(font)
    if role:
        item.setObjectName(role)
    else:
        item.setStyleSheet(f"color: {color}; background: transparent;")
    return item


def glyph(name, color=MUTED, size=20):
    view = QLabel()
    view.setPixmap(icon(name, color).pixmap(QSize(size, size), view.devicePixelRatioF()))
    view.setFixedSize(size, size)
    return view
