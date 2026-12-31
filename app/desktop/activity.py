"""呈现当前回合的真实进度，不解析聊天文本或工具参数。"""

from datetime import datetime
from itertools import groupby

from PySide6.QtCore import QEasingCurve, QElapsedTimer, QPropertyAnimation, QSize, QTimer, Qt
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
from app.desktop.theme import (
    ACCENT,
    CHAT_FONT_PX,
    COLORS,
    DANGER,
    MUTED,
    glyph,
    icon,
    label,
    school_badge,
    tip_text,
)
from app.services.contracts import GuidePreview, ShuttlePreview, SportsPreview, TaskPreview

NAMES = {
    "search_campus_guides": "检索深大办事指南",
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
    "memory.background": "后台整理个人记忆",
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
    "pending": "待审核",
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


SPORTS_AVAILABILITY = {
    "available": "有可约场地",
    "unavailable": "暂无可预约",
    "unknown": "余量未知",
    "unchecked": "已查时段",
}

AVATAR_SIZE = 32
HEADER_SPACING = 10
BODY_INDENT = AVATAR_SIZE + HEADER_SPACING


def assistant_header(sender="校园助手", when=None, model=None):
    """等待、流式输出及最终回答共用一份署名布局，切换时正文保持左对齐。"""
    row = QHBoxLayout()
    row.setSpacing(HEADER_SPACING)
    row.addWidget(school_badge(AVATAR_SIZE))
    row.addWidget(label(sender, CHAT_FONT_PX, bold=True))
    stamp = when or datetime.now()
    info = label(stamp.strftime("%H:%M"), 12, "secondary")
    details = stamp.strftime("%Y-%m-%d %H:%M")
    info.setToolTip(tip_text(f"{details}  ·  {model}" if model else details))
    row.addWidget(info)
    row.addStretch()
    return row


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
    if events and all(
        e.tool in ("search_szu_notices", "get_notice_detail")
        and e.status in ("ok", "empty", "partial")
        for e in events
    ):
        details = {e.status for e in events if e.tool == "get_notice_detail"}
        if "partial" in details:
            if "ok" in details:
                return "公文通 · 部分正文未读到", "info"
            return "已找到公文 · 暂未读到正文", "info"
        if "ok" in details:
            return "已读取公文正文", "check-circle"
        if all(e.status == "empty" for e in events):
            return "本地公文通 · 没有匹配项", "minus-circle"
        return "已查阅公文列表", "check-circle"
    if all(e.status in ("ok", "empty") for e in events):
        if events and all(e.tool == "search_campus_guides" for e in events):
            codes = {
                code
                for e in events
                if isinstance(e.preview, GuidePreview)
                for code in e.preview.codes
            }
            if codes:
                extra = sum(
                    len(e.preview.aspects) for e in events if isinstance(e.preview, GuidePreview)
                )
                if extra:
                    return (
                        f"办事指南 · {len(events)} 批检索 · {len(events) + extra} 个子问题 · {len(codes)} 份候选",
                        "book-open",
                    )
                return f"办事指南 · {len(events)} 次检索 · {len(codes)} 份候选", "book-open"
            found = any(e.item_count for e in events)
            return ("已查阅办事指南" if found else "未找到相关指南"), "book-open"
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
        self.setFixedSize(18, 18)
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
                pen = QPen(QColor(COLORS[role]), 2)
                pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                p.setPen(pen)
                p.drawArc(2, 2, 14, 14, self.angle * 16, span * 16)


def _timeline_groups(events):
    """仅合并连续的成功检索。跨工具去重，但不打乱实际调用顺序。"""
    groups = []
    seen = set()
    searched = False
    for step in events:
        preview = step.preview
        if (
            not isinstance(preview, GuidePreview)
            or step.status not in ("ok", "empty")
            or not (preview.topic or preview.codes)
        ):
            groups.append((step, []))
            continue
        if not groups or not groups[-1][1]:
            groups.append((step, []))
        topic = " ".join(preview.topic.split()) or "深大办事指南"
        if preview.aspects:
            topic = "\n".join([topic, *(" ".join(q.split()) for q in preview.aspects)])
        new = set(preview.new_codes or preview.codes) - seen
        if not preview.codes:
            result = "未匹配"
        elif new:
            result = f"新增 {len(new)} 份" if searched else f"{len(new)} 份候选"
        elif step.cached:
            result = "缓存 · 无新增"
        elif step.item_count:
            result = f"新增 {step.item_count} 段"
        else:
            result = "无新增"
        groups[-1][1].append(("补查" if searched else "检索", topic, result))
        seen.update(preview.codes)
        searched = True
    return groups


def _guide_rows(words, queries):
    """较长的检索过程先展示首查和最近两次补查，其他主题可就地展开。"""
    runs = [(query, len(list(group))) for query, group in groupby(queries)]
    middle = []
    for index, ((kind, topic, result), times) in enumerate(runs):
        item = QWidget()
        row = QHBoxLayout(item)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(9)
        row.addWidget(label(kind, 12, MUTED))
        name = label("", 13)
        title, *aspects = topic.splitlines()
        short = name.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 238)
        name.setText(f"{short} 等 {1 + len(aspects)} 项" if aspects else short)
        name.setToolTip(tip_text(topic))
        name.setWordWrap(True)
        row.addWidget(name)
        count = label(result if times == 1 else f"{result} × {times}", 12, role="counter")
        row.addWidget(count, 0, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch()
        if len(runs) > 4 and 0 < index < len(runs) - 2:
            item.hide()
            middle.append(item)
        words.addWidget(item)
    if middle:
        more = QPushButton(objectName="moreQueries")
        more.setCheckable(True)
        more.setCursor(Qt.CursorShape.PointingHandCursor)

        def expand(opened):
            more.setText("收起补查" if opened else f"展开另外 {len(middle)} 项补查")
            for item in middle:
                item.setVisible(opened)

        more.toggled.connect(expand)
        expand(False)
        words.insertWidget(1, more, 0, Qt.AlignmentFlag.AlignLeft)


def timeline(events, running=None):
    body = QWidget()
    column = QVBoxLayout(body)
    column.setSpacing(0)
    column.setContentsMargins(0, 0, 0, 0)
    items = _timeline_groups(events)
    if running:
        items.append((running, []))
    for index, (step, queries) in enumerate(items):
        active = step is running
        row = QHBoxLayout()
        row.setSpacing(9)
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
            color = DANGER if step.status in FAILED else ACCENT if step.status in OK else MUTED
            marker = glyph(symbol, color, 18)
        track.addWidget(marker)
        if index + 1 < len(items):
            rule = QFrame(objectName="stepLine")
            rule.setMinimumHeight(9)
            track.addWidget(rule, 1, Qt.AlignmentFlag.AlignHCenter)
        else:
            track.addStretch()
        row.addLayout(track)
        words = QVBoxLayout()
        words.setSpacing(6)
        words.setContentsMargins(0, 0, 0, 10 if index + 1 < len(items) else 0)
        row.addLayout(words, 1)
        column.addLayout(row)
        if queries:
            _guide_rows(words, queries)
            continue
        title = NAMES.get(step.tool, "调用工具")
        if active:
            text = f"正在{title}…"
        elif step.tool == "search_szu_notices" and step.status == "empty":
            text = "本地公文通 · 本次没有匹配项"
        elif (
            step.tool == "search_szu_notices"
            and step.status == "ok"
            and step.item_count is not None
        ):
            text = f"公文列表 · 本次返回 {step.item_count} 条"
        elif step.tool == "get_notice_detail" and step.status == "partial":
            text = "已取得列表信息 · 暂未读到正文"
        elif step.status == "ok" and step.tool == "list_tasks" and step.item_count is not None:
            text = f"已查看 {step.item_count} 项待办"
        elif step.status == "ok" and isinstance(step.preview, SportsPreview):
            result = SPORTS_AVAILABILITY.get(step.preview.availability, "已完成")
            text = f"{title}  ·  {result}"
        elif (
            step.status == "ok"
            and step.tool == "query_sports_venues"
            and step.item_count is not None
        ):
            text = f"场馆目录匹配 {step.item_count} 项  ·  未核实场次余量"
        else:
            result = STATUS.get(
                step.status,
                "未完成" if step.status in FAILED else "已完成" if step.status in OK else "已返回",
            )
            text = f"{title}  ·  {result}"
        caption = label(
            text + ("  ·  缓存" if step.cached else ""),
            13,
            ACCENT if active else COLORS["ink"],
            bold=active,
        )
        caption.setToolTip(title)
        caption.setWordWrap(True)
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
        elif isinstance(preview, SportsPreview):
            scope = (
                preview.campus,
                preview.sport,
                preview.mode,
                f"{preview.day:%m/%d}",
                preview.time_range,
            )
            detail = " · ".join(filter(None, scope))
            if preview.message:
                detail += "\n" + preview.message
            note = label(detail, 13, MUTED)
            note.setWordWrap(True)
            words.addWidget(note)
        elif isinstance(preview, ShuttlePreview):
            hint = " → ".join(filter(None, [preview.origin, preview.destination]))
            if hint:
                words.addWidget(label(hint, 13, MUTED))
    return body


class ToolDisclosure(QWidget):
    def __init__(self, events, running=None, *, expanded=False, live=False):
        super().__init__()
        stack = QVBoxLayout(self)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(6)
        title, symbol = ("正在处理", "activity") if running else summary(events)
        color = (
            DANGER if symbol == "warning-circle" else MUTED if symbol == "minus-circle" else ACCENT
        )
        toggle = QPushButton(icon(symbol, color), " " + title, objectName="toolSummary")
        toggle.setProperty("running", bool(running))
        toggle.setAccessibleName(title)
        toggle.setIconSize(QSize(16, 16))
        toggle.setCheckable(True)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        arrow = QHBoxLayout(toggle)
        arrow.setContentsMargins(0, 0, 7, 0)
        arrow.addStretch()
        caret = glyph("caret-right", size=13)
        caret.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        arrow.addWidget(caret)
        stack.addWidget(toggle, 0, Qt.AlignmentFlag.AlignLeft)
        self.toggle = toggle
        detail = QFrame(objectName="toolDetail")
        inner = QVBoxLayout(detail)
        inner.setContentsMargins(10, 9, 10, 9)
        inner.setSpacing(8)
        inner.addWidget(timeline(events, running))
        if not running and not live and not any(e.tool == "search_campus_guides" for e in events):
            # 不重复铺满相同的调试行，工具顺序和缓存状态仍可核对。
            rows = (f"{e.tool} · {e.status}" + (" · 缓存" if e.cached else "") for e in events)
            lines = []
            for text, group in groupby(rows):
                count = sum(1 for _ in group)
                lines.append(text if count == 1 else f"{text} × {count}")
            trace = label("\n".join(lines), 12, role="toolSteps")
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
        self.column.setContentsMargins(2, 0, 8, 0)
        self.column.setSpacing(6)
        self.column.addLayout(assistant_header())
        self.panel = None
        self.candidate = None
        self.waiting = QWidget()
        row = QHBoxLayout(self.waiting)
        row.setContentsMargins(BODY_INDENT, 3, 0, 0)
        row.setSpacing(8)
        row.addWidget(Spinner(self.waiting))
        self.phase = label("", 13, ACCENT)
        row.addWidget(self.phase)
        self.elapsed = label("", 13, MUTED)
        row.addWidget(self.elapsed)
        row.addStretch()
        self.column.addWidget(self.waiting)
        self.waiting.hide()
        self.clock = QElapsedTimer()
        self.clock.start()
        self.timer = QTimer(self, interval=1000)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.timeout.connect(self.tick)

    def tick(self):
        seconds = self.clock.elapsed() // 1000
        self.elapsed.setText(f"·  {seconds} 秒" if seconds else "")

    def wait_for(self, phase):
        self.phase.setText(phase)
        self.tick()
        self.waiting.show()
        if not self.timer.isActive():
            self.timer.start()

    def show_candidate(self, footer):
        if self.candidate:
            self.column.removeWidget(self.candidate)
            self.candidate.hide()
            self.candidate.deleteLater()
        self.candidate = footer
        if footer:
            footer.layout().setContentsMargins(BODY_INDENT, 2, 0, 2)
            self.column.insertWidget(2, footer)

    def display(self, steps, running):
        expanded = True
        if self.panel:
            expanded = self.panel.toggle.isChecked()
            self.column.removeWidget(self.panel)
            self.panel.hide()
            self.panel.deleteLater()
        self.panel = ToolDisclosure(steps, running, expanded=expanded, live=True)
        self.panel.layout().setContentsMargins(BODY_INDENT, 0, 0, 3)
        self.column.insertWidget(1, self.panel)
        if running:
            self.timer.stop()
            self.waiting.hide()
        else:
            self.wait_for("正在整理结果…")
