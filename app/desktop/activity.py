"""呈现当前回合的真实进度，不解析聊天文本或工具参数。"""

from datetime import datetime

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, QSize, QTimer, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import selectable
from app.desktop.theme import ACCENT, COLORS, MUTED, glyph, icon, label, school_badge, tip_text
from app.services.contracts import ShuttlePreview, SportsPreview, TaskPreview

NAMES = {
    "search_campus_guides": "检索深大图书馆指南",
    "list_tasks": "查看待办",
    "task_history": "查看任务历史",
    "read_task_source": "读取任务来源",
    "delete_tasks": "删除待办",
    "save_task": "更新待办",
    "propose_tasks": "添加待办",
    "reopen_task_draft": "恢复待确认操作",
    "recall_operations": "找回历史操作",
    "skip_memory": "跳过记忆处理",
    "resolve_task_target": "定位待办",
    "get_user_profile": "读取个人资料",
    "get_study_preferences": "查看学习偏好",
    "search_memories": "检索个人记忆",
    "propose_profile_update": "整理个人资料",
    "propose_preference_update": "整理学习偏好",
    "propose_portrait_update": "整理个人画像",
    "get_shuttle_routes": "查询小巴路线",
    "get_shuttle_location": "查询小巴位置",
    "get_shuttle_watch": "查看到站提醒",
    "update_shuttle_watch": "调整到站提醒",
    "watch_shuttle": "设置到站提醒",
    "stop_shuttle_watch": "关闭到站提醒",
    "query_sports_venues": "查询体育场馆余量",
    "list_sports_bookings": "查看我的预约",
    "book_sports_venue": "处理场馆预约",
    "cancel_sports_booking": "处理取消预约",
    "get_sports_rules": "查阅预约须知",
    "search_szu_notices": "查阅公文通",
    "get_notice_detail": "读取公文正文",
    "sync_szu_notices": "同步公文通",
    "mark_notice_read": "更新公文已读状态",
}
OK = {
    "ok",
    "empty",
    "saved",
    "watching",
    "stopped",
    "active",
    "unchanged",
    "displayed_locally",
    "booked",
    "cancelled_order",
    "already_active",
}
FAILED = {"error", "failed", "unavailable", "invalid", "timeout"}
STATUS = {
    "cancelled": "已取消",
    "declined": "未确认",
    "pending_payment": "待支付",
    "unverified": "结果待核对",
    "existing_order": "已有订单",
    "booked": "已预约",
    "cancelled_order": "已取消预约",
    "already_active": "提醒已开启",
    "skipped": "已跳过",
    "partial": "仅获取部分信息",
    "unavailable": "暂不可用",
    "empty": "没有匹配项",
    "inactive": "未开启",
    "not_set": "未设置",
    "blocked": "未执行",
    "needs_selection": "需要选择",
    "query_first": "需要先查询",
    "saved": "已保存",
    "unchanged": "无变更",
    "active": "已开启",
    "watching": "提醒中",
    "stopped": "已停止",
}


def fade(widget):
    if not getattr(widget.window(), "motion", False) or widget.graphicsEffect():
        return
    effect = QGraphicsOpacityEffect(widget)
    widget.setGraphicsEffect(effect)
    animation = QPropertyAnimation(effect, b"opacity", widget)
    animation.setStartValue(0.25)
    animation.setEndValue(1.0)
    animation.setDuration(180)
    animation.setEasingCurve(QEasingCurve.Type.OutCubic)
    animation.finished.connect(lambda: widget.setGraphicsEffect(None))
    animation.start(QPropertyAnimation.DeletionPolicy.DeleteWhenStopped)


def summary(events):
    if all(e.status in ("ok", "empty") for e in events):
        if events and all(e.tool == "search_campus_guides" for e in events):
            found = any(e.item_count for e in events)
            return ("已查阅图书馆指南" if found else "未找到相关指南"), "book-open"
        if all(e.tool in ("search_szu_notices", "get_notice_detail") for e in events):
            return "已查阅公文通", "check-circle"
        if len(events) == 1 and events[0].tool == "list_tasks":
            n = events[0].item_count
            return (f"已查看 {n} 项待办" if n is not None else "已查看待办"), "check-circle"
    if events and events[-1].status in (
        "pending_payment",
        "unverified",
        "existing_order",
        "booked",
        "cancelled_order",
    ):
        state = events[-1].status
        return "场馆预约 · " + STATUS[state], "check-circle" if state in OK else "clock"
    failures = sum(e.status in FAILED for e in events)
    if failures:
        return f"{len(events)} 次调用 · {failures} 次未完成", "warning-circle"
    if len(events) == 1 and events[0].status == "cancelled":
        return "操作已取消", "minus-circle"
    if all(e.status in OK for e in events):
        return f"已完成 {len(events)} 项操作", "check-circle"
    return f"工具记录 · {len(events)} 次调用", "activity"


class Spinner(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.setFixedSize(21, 21)
        self.angle = 0
        self.timer = QTimer(self, interval=40)
        self.timer.timeout.connect(self.advance)

    def showEvent(self, event):
        if getattr(self.window(), "motion", False):
            self.timer.start()
        super().showEvent(event)

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def advance(self):
        self.angle = (self.angle - 14) % 360
        self.update()

    def paintEvent(self, event):
        with QPainter(self) as p:
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            for role, span in (("selection", 360), ("accent", 102)):
                pen = QPen(QColor(COLORS[role]), 2.5)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawArc(3, 3, 15, 15, self.angle * 16, span * 16)


def timeline(events, running=None):
    body = QWidget()
    column = QVBoxLayout(body)
    column.setSpacing(0)
    column.setContentsMargins(1, 4, 0, 0)
    items = [*events, *([running] if running else [])]
    for index, step in enumerate(items):
        active = step is running
        row = QHBoxLayout()
        row.setSpacing(11)
        track = QVBoxLayout()
        track.setSpacing(3)
        if active:
            marker = Spinner(body)
        else:
            symbol = (
                "check-circle"
                if step.status in OK
                else "warning-circle"
                if step.status in FAILED
                else "minus-circle"
            )
            marker = glyph(symbol, ACCENT if step.status in OK else MUTED, 21)
        track.addWidget(marker)
        if index + 1 < len(items):
            rule = QFrame(objectName="stepLine")
            rule.setMinimumHeight(15)
            track.addWidget(rule, 1, Qt.AlignmentFlag.AlignHCenter)
        else:
            track.addStretch()
        row.addLayout(track)
        words = QVBoxLayout()
        words.setSpacing(9)
        words.setContentsMargins(0, 0, 0, 12 if index + 1 < len(items) else 0)
        title = NAMES.get(step.tool, "调用工具")
        if active:
            text = f"正在{title}…"
        elif step.status == "ok" and step.tool == "list_tasks" and step.item_count is not None:
            text = f"已查看 {step.item_count} 项待办"
        else:
            result = STATUS.get(
                step.status,
                "未完成" if step.status in FAILED else "已完成" if step.status in OK else "已返回",
            )
            text = f"{title}  ·  {result}"
        caption = label(
            text + ("  ·  缓存" if step.cached else ""),
            14,
            ACCENT if active else COLORS["ink"],
            bold=active,
        )
        caption.setToolTip(step.tool)
        words.addWidget(caption)
        preview = step.preview
        if active and isinstance(preview, SportsPreview):
            tile = QFrame(objectName="liveTile")
            tile.setMaximumWidth(510)
            layout = QHBoxLayout(tile)
            layout.setContentsMargins(14, 10, 14, 10)
            layout.addWidget(
                glyph("barbell" if "健身" in preview.sport else "basketball", ACCENT, 23)
            )
            layout.addSpacing(6)
            block = QVBoxLayout()
            block.setSpacing(4)
            title = label(preview.sport, 14, bold=True)
            title.setWordWrap(True)
            block.addWidget(title)
            meta = "   ·   ".join(
                filter(
                    None, (preview.campus, preview.day.strftime("%m 月 %d 日"), preview.time_range)
                )
            )
            block.addWidget(label(meta, 13, MUTED))
            layout.addLayout(block, 1)
            layout.addWidget(glyph("dots-three-bold", ACCENT, 20))
            tile_row = QHBoxLayout()
            tile_row.addWidget(tile, 1)
            tile_row.addStretch()
            words.addLayout(tile_row)
        elif isinstance(preview, TaskPreview) and preview.items:
            tags = QHBoxLayout()
            for item in preview.items[:3]:
                chip = label("", 12, role="counter")
                chip.setText(
                    chip.fontMetrics().elidedText(item.title, Qt.TextElideMode.ElideRight, 84)
                )
                chip.setToolTip(tip_text(item.title))
                tags.addWidget(chip)
            tags.addStretch()
            words.addLayout(tags)
        elif isinstance(preview, (SportsPreview, ShuttlePreview)):
            hint = (
                f"{preview.campus} · {preview.sport} · {preview.day:%m 月 %d 日}"
                if isinstance(preview, SportsPreview)
                else " → ".join(filter(None, [preview.origin, preview.destination]))
            )
            if hint:
                words.addWidget(label(hint, 13, MUTED))
        row.addLayout(words, 1)
        column.addLayout(row)
    return body


class ToolDisclosure(QWidget):
    def __init__(self, events, running=None, *, expanded=False):
        super().__init__()
        stack = QVBoxLayout(self)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(7)
        title, symbol = ("正在处理", "activity") if running else summary(events)
        toggle = QPushButton(
            icon(symbol, ACCENT if running else MUTED), "  " + title, objectName="toolSummary"
        )
        toggle.setProperty("running", bool(running))
        toggle.setIconSize(QSize(18, 18))
        toggle.setCheckable(True)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        arrow = QHBoxLayout(toggle)
        arrow.setContentsMargins(0, 0, 1, 0)
        arrow.addStretch()
        caret = glyph("caret-right", size=13)
        caret.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        arrow.addWidget(caret)
        stack.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.toggle = toggle
        detail = QWidget()
        inner = QVBoxLayout(detail)
        inner.setContentsMargins(1, 0, 0, 0)
        inner.addWidget(timeline(events, running))
        if not running:
            trace = label(
                "\n".join(
                    f"{e.tool} · {e.status}" + (" · 缓存" if e.cached else "") for e in events
                ),
                12,
                MUTED,
            )
            trace.setObjectName("toolSteps")
            trace.setWordWrap(True)
            selectable(trace)
            trace.hide()
            toggle.toggled.connect(trace.setVisible)
            inner.addWidget(trace)
        stack.addWidget(detail)
        detail.hide()

        def expand(opened):
            detail.setVisible(opened)
            name = "caret-down" if opened else "caret-right"
            caret.setProperty("glyph", [name, MUTED, 13])
            caret.setPixmap(icon(name).pixmap(caret.size(), caret.devicePixelRatioF()))

        toggle.toggled.connect(expand)
        toggle.setChecked(expanded)


class LiveActivity(QWidget):
    """独立于临时模型草稿，RESET 时保留已发生的操作。"""

    def __init__(self):
        super().__init__()
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(2, 0, 16, 0)
        head = QHBoxLayout()
        head.setSpacing(12)
        head.addWidget(school_badge(34))
        head.addWidget(label("校园助手", 14, bold=True))
        head.addWidget(label(datetime.now().strftime("%H:%M"), 12, MUTED))
        head.addStretch()
        self.column.addLayout(head)
        self.panel = None

    def display(self, steps, running):
        expanded = True
        if self.panel:
            expanded = self.panel.toggle.isChecked()
            self.column.removeWidget(self.panel)
            self.panel.hide()
            self.panel.deleteLater()
        self.panel = ToolDisclosure(steps, running, expanded=expanded)
        self.panel.layout().setContentsMargins(46, 5, 0, 3)
        self.column.addWidget(self.panel)
