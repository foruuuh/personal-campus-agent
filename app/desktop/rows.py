"""资料和待办的双行列表。保留 Qt 原生的选择、键盘导航与行索引。"""

from dataclasses import dataclass
from functools import lru_cache

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QPen
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QStyle, QStyledItemDelegate

from app.desktop.theme import COLORS, icon


@dataclass(frozen=True)
class Row:
    title: str
    subtitle: str
    trailing: str = ""
    symbol: str = ""
    tone: str = "muted"
    muted: bool = False


@lru_cache(maxsize=64)
def _mark(symbol, color):
    return icon(symbol, color)


class _RowDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        row = index.data(Qt.ItemDataRole.UserRole)
        if not isinstance(row, Row):
            return super().paint(painter, option, index)
        state = QStyle.StateFlag
        selected = bool(option.state & state.State_Selected)
        hover = bool(option.state & state.State_MouseOver)
        focused = bool(option.state & state.State_HasFocus)
        rect = option.rect.adjusted(3, 2, -3, -2)
        painter.save()
        painter.setClipRect(option.rect)
        painter.setRenderHint(painter.RenderHint.Antialiasing)
        if selected or hover or focused:
            painter.setPen(QPen(QColor(COLORS["focus"])) if focused else Qt.PenStyle.NoPen)
            painter.setBrush(QColor(COLORS["brand" if selected else "subtle"]))
            painter.drawRoundedRect(rect, 9, 9)
        box = rect.adjusted(12, 0, -12, 0)
        if row.symbol:
            mark = QRect(box.left(), box.center().y() - 9, 19, 19)
            _mark(row.symbol, COLORS[row.tone]).paint(painter, mark)
            box.setLeft(box.left() + 29)

        def draw(text, area, color):
            painter.setPen(QColor(COLORS[color]))
            painter.drawText(
                area, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                painter.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, area.width()),
            )

        font = QFont(option.font)
        font.setPixelSize(12)
        font.setWeight(QFont.Weight.Normal)
        painter.setFont(font)
        if row.trailing:
            width = min(box.width() * 2 // 5, painter.fontMetrics().horizontalAdvance(row.trailing) + 2)
            tail = QRect(box.right() - width + 1, box.top(), width, box.height())
            draw(row.trailing, tail, row.tone)
            box.setRight(tail.left() - 10)
        split = box.center().y() + 2
        if row.subtitle:
            draw(row.subtitle, QRect(box.x(), split, box.width(), 20), "muted")
            box = QRect(box.x(), split - 23, box.width(), 22)
        font.setPixelSize(14)
        font.setWeight(QFont.Weight.Medium)
        painter.setFont(font)
        draw(row.title, box, "muted" if row.muted else "ink")
        painter.restore()


def install_rows(table):
    """以首列呈现整行，其他列仍保留结构化字段。"""
    table.setObjectName("twoLineList")
    table.horizontalHeader().hide()
    table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    for column in range(1, table.columnCount()):
        table.hideColumn(column)
    table.verticalHeader().setDefaultSectionSize(64)
    table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
    table.setMouseTracking(True)
    table.setItemDelegate(_RowDelegate(table))
