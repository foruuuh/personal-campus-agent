"""把一组明确的起止时间排成时间轴。保留原文供复制、归档和模型续聊。"""

import re
from dataclasses import dataclass

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QFrame, QHBoxLayout, QSizePolicy, QVBoxLayout

from app.desktop.menus import selectable
from app.desktop.cards import action
from app.desktop.theme import ACCENT, CHAT_FONT_PX, COLORS, MUTED, glyph, label

_TIME = r"(?:[01]?\d|2[0-3]):[0-5]\d"
_SLOT = re.compile(
    rf"^(?:[-+*•]\s*|\d+[.、)]\s*)?({_TIME})\s*(?:[-–—~～至]|->)\s*({_TIME})(?:\s+|[：:|，、]\s*)(.+)$"
)
_TITLE = re.compile(r"^(?:#{1,6}\s+|\*\*)(.{1,60}?)(?:\*\*)?$")
_TAG = re.compile(r"(?:【([^】]{1,8})】|\[([^\]]{1,8})\])\s*$")


@dataclass(frozen=True)
class Slot:
    start: str
    end: str
    minutes: int
    text: str
    tag: str


@dataclass(frozen=True)
class Schedule:
    before: str
    title: str
    slots: list[Slot]
    after: str


def _minutes(value):
    hours, minutes = value.split(":")
    return int(hours) * 60 + int(minutes)


def _table_lines(lines):
    """只转换列义明确的两列日程表。其他内容原样交给 Markdown。"""
    indices = [i for i, line in enumerate(lines) if "|" in line]
    if not indices:
        return lines
    first, last = indices[0], indices[-1]
    rows = [line.strip().strip("|").split("|") for line in lines[first : last + 1]]
    if len(rows) < 4 or any(len(row) != 2 for row in rows):
        return None
    left, right = (cell.strip(" *") for cell in rows[0])
    if left not in ("时间", "时段", "时间段") or right not in (
        "任务",
        "内容",
        "学习内容",
        "安排",
        "活动",
        "计划",
    ):
        return None
    if not all(re.fullmatch(r":?-{2,}:?", x.strip()) for x in rows[1]):
        return None
    result = []
    for time, body in rows[2:]:
        line = time.strip().replace("**", "").replace("：", ":") + " " + body.strip()
        if not _SLOT.fullmatch(line):
            return None
        result.append(line)
    return [*lines[:first], *result, *lines[last + 1 :]]


def parse_schedule(text: str) -> Schedule | None:
    # 不拆代码、复杂表格或多个时间表，有歧义时沿用原来的 Markdown 排版。
    if any(token in text for token in ("~~~", "```")):
        return None
    lines = _table_lines(text.splitlines())
    if not lines:
        return None
    slots = []
    start = end = previous = 0
    for idx, source in enumerate(lines):
        if not source.strip():
            continue
        line = re.sub(r"(?<=\d)：(?=\d)", ":", source.strip().replace("**", ""))
        match = _SLOT.fullmatch(line)
        if not match:
            continue
        if slots and any(x.strip() for x in lines[end:idx]):
            return None
        left, right, body = match.groups()
        first, last = _minutes(left), _minutes(right)
        if first < previous or last <= first or len(body) > 130 or "`" in body or "](" in body:
            return None
        if not slots:
            start = idx
        end, previous = idx + 1, last
        tag = _TAG.search(body)
        activity = body[: tag.start()].strip() if tag else body.strip()
        if not activity:
            return None
        slots.append(
            Slot(left, right, last - first, activity, tag[0].strip(" 【】[]") if tag else "")
        )
    if not 2 <= len(slots) <= 12:
        return None
    before = "\n".join(lines[:start]).strip().splitlines()
    title = "时间安排"
    if before and (heading := _TITLE.fullmatch(before[-1].strip())):
        title = heading[1].strip(" *")
        before.pop()
    return Schedule("\n".join(before).strip(), title, slots, "\n".join(lines[end:]).strip())


def scheduled_sport(line: str) -> str | None:
    """给日程中的单独运动时段附上场馆入口，不推断日期或修改预约。"""
    slot = _SLOT.fullmatch(line.replace("**", "").replace("：", ":"))
    if slot and _minutes(slot[1]) < _minutes(slot[2]):
        sports = ("健身", "羽毛球", "游泳", "篮球", "网球", "乒乓球")
        matches = [name for name in sports if name in slot[3]]
        if len(matches) == 1:
            return matches[0]
    return None


def _activity(slot):
    # 仅供显示。优先使用回答附带的分类，不给用户或任务写入新标签。
    for pattern, symbol, name in (
        ("休息|喝水|放松|散步", "coffee", "休息"),
        ("调参|调整|对比|比较", "sliders", "对比分析"),
        ("实现|编程|代码|Python|NumPy", "code", "代码实践"),
        ("推导|推一遍|公式|理论", "chart-line", "理论推导"),
        ("复习|梳理|回顾|总结", "book-open", "复习整理"),
    ):
        if re.search(pattern, slot.text, re.IGNORECASE):
            return symbol, slot.tag or name
    return "clock", slot.tag


class ScheduleCard(QFrame):
    def __init__(self, plan: Schedule):
        super().__init__()
        self.setObjectName("schedule")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        box = QVBoxLayout(self)
        box.setContentsMargins(0, 0, 0, 0)
        box.setSpacing(0)
        strip = QFrame(objectName="scheduleHead")
        head = QHBoxLayout(strip)
        head.setContentsMargins(17, 14, 17, 14)
        head.setSpacing(8)
        head.addWidget(glyph("timer", ACCENT, 20))
        title = label(plan.title, 16, bold=True)
        title.setWordWrap(True)
        head.addWidget(title, 1)
        total = sum(item.minutes for item in plan.slots)
        head.addWidget(label(f"共 {total} 分钟", 14, bold=True, role="badge"))
        box.addWidget(strip)
        grid = QVBoxLayout()
        grid.setContentsMargins(17, 10, 17, 16)
        grid.setSpacing(0)
        self.tags = []
        self.numbers = []
        for i, slot in enumerate(plan.slots):
            row = QHBoxLayout()
            row.setSpacing(10)
            row.setContentsMargins(0, 0, 0, 0)
            clock = label(f"{slot.start} – {slot.end}", 15, bold=True)
            clock.setFixedWidth(104)
            row.addWidget(clock)
            duration = label(f"{slot.minutes}分钟", 13, role="duration")
            duration.setAlignment(Qt.AlignmentFlag.AlignCenter)
            duration.setFixedSize(63, 25)
            row.addWidget(duration)
            marker = QVBoxLayout()
            marker.setSpacing(4)
            for j, visible in enumerate((i > 0, i < len(plan.slots) - 1)):
                if j:
                    marker.addWidget(
                        glyph("circle-fill", ACCENT, 13), 0, Qt.AlignmentFlag.AlignCenter
                    )
                line = QFrame()
                line.setFixedWidth(2)
                line.setMinimumHeight(13)
                if visible:
                    line.setObjectName("timeline")
                marker.addWidget(line, 1, Qt.AlignmentFlag.AlignHCenter)
            row.addLayout(marker)
            body = label(slot.text, CHAT_FONT_PX)
            body.setWordWrap(True)
            selectable(body)
            body.setContentsMargins(2, 6, 0, 6)
            row.addWidget(body, 1)
            symbol, tag = _activity(slot)
            if tag:
                badge = QFrame(objectName="activityTag")
                content = QHBoxLayout(badge)
                content.setSpacing(4)
                content.setContentsMargins(7, 3, 7, 3)
                content.addWidget(glyph(symbol, ACCENT, 15))
                caption = label(tag, 13, ACCENT)
                caption.setMinimumWidth(caption.fontMetrics().horizontalAdvance(tag) + 1)
                content.addWidget(caption)
                self.tags.append((badge, bool(slot.tag)))
                row.addWidget(badge, 0, Qt.AlignmentFlag.AlignVCenter)
            number = label(f"{i + 1:02}", 14, MUTED)
            self.numbers.append(number)
            row.addWidget(number)
            grid.addLayout(row)
        self.tail = plan.after
        if self.tail and len(self.tail) <= 110 and not any(c in self.tail for c in "\n#*[]`"):
            tip = QFrame(objectName="studyTip")
            content = QHBoxLayout(tip)
            content.setContentsMargins(12, 9, 12, 9)
            content.addWidget(glyph("lightbulb", COLORS["favorite"], 18))
            note = label(self.tail, 15)
            note.setWordWrap(True)
            selectable(note)
            content.addWidget(note, 1)
            self.tail = ""
            grid.addSpacing(9)
            grid.addWidget(tip)
        grid.addSpacing(8)
        draft = "\n".join(f"{s.start} – {s.end}  {s.text}" for s in plan.slots)
        add = action("check-square", "整理成待办", lambda: self.draft_tasks(draft))
        add.setToolTip("将计划带入输入框，编辑后发送")
        grid.addWidget(add, 0, Qt.AlignmentFlag.AlignRight)
        box.addLayout(grid)

    def draft_tasks(self, draft):
        window = self.window()
        if window.worker:
            return
        if window.local or not window.page.session.board:
            window.status.setText("请在支持待办的会话中开启模型对话。")
            window.status.show()
            return
        prior = window.editor.toPlainText()
        request = "请把下面的计划整理成待办，让我核对。\n" + draft
        if not prior.endswith(request):
            window.compose((prior + "\n" if prior else "") + request)
        window.editor.setFocus()

    def resizeEvent(self, event):
        width = event.size().width()
        for item, explicit in self.tags:
            item.setVisible(explicit or width >= 675)
        for item in self.numbers:
            item.setVisible(width >= 600)
        super().resizeEvent(event)
