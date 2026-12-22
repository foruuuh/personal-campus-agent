"""桌面文字、图标与主题色。"""

from pathlib import Path

import qtawesome as qta
from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QLabel

HERE = Path(__file__).parent
INK = "#1c2330"
ACCENT = "#5159d9"
MUTED = "#697181"


def icon(name: str, color: str = MUTED):
    return qta.icon("ph." + name, color=color, color_disabled=color)


def label(text: str, size=14, color=INK, *, bold=False):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    font = item.font()
    font.setPixelSize(size)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    item.setFont(font)
    item.setStyleSheet(f"color: {color}; background: transparent;")
    return item


def glyph(name, color=MUTED, size=20):
    view = QLabel()
    view.setPixmap(icon(name, color).pixmap(QSize(size, size), view.devicePixelRatioF()))
    view.setFixedSize(size, size)
    return view
