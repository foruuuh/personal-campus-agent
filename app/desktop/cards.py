"""对话中的操作只绑定到本轮工具返回的对象，跳转前不发起网络请求。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
)
from app.desktop.menus import selectable
from app.desktop.activity import fade
from app.desktop.theme import ACCENT, MUTED, glyph, icon, label
from app.services import StorageError
from app.services.contracts import (
    CAMPUSES,
    TaskConflict,
    TaskPreview,
    SportsPreview,
    ShuttlePreview,
)
from app.services.sports import SportsQuery


def action(name, title, run, *, primary=False):
    item = QPushButton(title, objectName="cardAction" if primary else "cardLink")
    if name:
        item.setIcon(icon(name, "white" if primary else ACCENT))
    item.clicked.connect(run)
    item.setCursor(Qt.CursorShape.PointingHandCursor)
    return item


def caption(text, *, bold=False):
    item = label(text, 14 if bold else 13, color=ACCENT if bold else MUTED, bold=bold)
    item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    item.setWordWrap(True)
    return item


class Card(QFrame):
    def __init__(self, symbol, title, detail=""):
        super().__init__(objectName="resultCard")
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(15, 12, 15, 12)
        self.column.setSpacing(10)
        self.head = QHBoxLayout()
        self.head.setSpacing(10)
        badge = glyph(symbol, ACCENT, 20)
        badge.setFixedSize(33, 33)
        badge.setObjectName("softMark")
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.head.addWidget(badge)
        title_view = label(title, 14, bold=True)
        title_view.setWordWrap(True)
        self.head.addWidget(title_view)
        if detail:
            self.head.addWidget(caption(detail), 1)
        else:
            self.head.addStretch()
        self.column.addLayout(self.head)

    def footer(self, hint, title, run):
        row = QHBoxLayout()
        row.addWidget(glyph("clock", MUTED, 15))
        row.addWidget(caption(hint), 1)
        self.go = action("", title, run, primary=True)
        row.addWidget(self.go)
        self.column.addWidget(QFrame(objectName="line"))
        self.column.addLayout(row)


class TaskToggle(QPushButton):
    def __init__(self, item):
        super().__init__(objectName="taskToggle")
        self.item = item
        self.setFixedSize(22, 22)
        self.setIcon(icon("circle", MUTED))
        self.setToolTip("标记完成")
        self.setAccessibleName(f"标记完成 {item.title}")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(self.complete)

    def complete(self):
        window = self.window()
        board = window.page.session.board
        if not board or window.worker:
            return
        if (
            QMessageBox.question(
                self,
                "完成待办",
                f"将「{self.item.title}」标记为已完成？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            != QMessageBox.StandardButton.Yes
        ):
            return
        try:
            board.complete(self.item.key, self.item.version)
        except (StorageError, TaskConflict) as exc:
            QMessageBox.information(self, "请重新查看待办", str(exc))
            return
        self.setEnabled(False)
        self.setIcon(icon("check-circle-fill", ACCENT))
        self.setToolTip("已完成")
        self.setAccessibleName(f"已完成 {self.item.title}")
        fade(self)
        window.refresh()


class TaskList(QFrame):
    def __init__(self, items):
        super().__init__(objectName="resultCard")
        column = QVBoxLayout(self)
        column.setContentsMargins(13, 1, 16, 1)
        column.setSpacing(0)
        for index, item in enumerate(items[:5]):
            if index:
                column.addWidget(QFrame(objectName="line"))
            row = QHBoxLayout()
            row.setContentsMargins(0, 10, 0, 10)
            row.setSpacing(10)
            row.addWidget(TaskToggle(item))
            task = label(item.title, 14, bold=True)
            task.setWordWrap(True)
            task.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            selectable(task)
            row.addWidget(task, 5)
            row.addWidget(
                caption("截止 " + item.due[5:].replace("-", "/") if item.due else "未设截止时间"), 3
            )
            role, level = {
                "high": ("High", "高"),
                "medium": ("Medium", "中"),
                "low": ("Low", "低"),
            }[item.priority]
            row.addWidget(
                label("●  " + level, 12, bold=True, role="priority" + role),
                0,
                Qt.AlignmentFlag.AlignVCenter,
            )
            column.addLayout(row)
        if len(items) > 5:
            column.addWidget(
                action(
                    "check-square", f"查看全部 {len(items)} 项", lambda: self.window().show_tasks()
                )
            )


class SportsCard(Card):
    def __init__(self, preview):
        super().__init__(
            "barbell" if "健身" in preview.sport else "basketball",
            preview.sport,
            f"{preview.campus} · {preview.day:%m 月 %d 日}"
            + (" · " + preview.mode if preview.mode else ""),
        )
        self.preview = preview
        self.badge = label("", 12, role="slotStatus")
        self.head.addWidget(self.badge)
        self.group = QButtonGroup(self)
        self.slots = preview.slots
        self.buttons = []
        self.lines = []
        selected = next((i for i, s in enumerate(self.slots) if s.state == "可预约"), None)
        if selected is None:
            selected = next((i for i, s in enumerate(self.slots) if s.state == "查余量"), None)
        self.initial = (selected or 0) // 3
        for i, slot in enumerate(self.slots):
            if not i % 3:
                line = QFrame()
                layout = QHBoxLayout(line)
                layout.setContentsMargins(0, 0, 0, 0)
                layout.setSpacing(7)
                self.column.addWidget(line)
                self.lines.append(line)
            button = QPushButton(objectName="timeOption")
            button.setCheckable(True)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setEnabled(slot.state in ("可预约", "查余量"))
            button.setAccessibleName(f"{slot.time} {slot.state}")
            button.setToolTip(f"{slot.time} · {slot.state}")
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            self.group.addButton(button, i)
            self.buttons.append(button)
            layout.addWidget(button, 1)
        if len(self.lines) > 1:
            self.more = action("", "展开全部时段", self.fold)
            self.more.setCheckable(True)
            self.column.addWidget(self.more, 0, Qt.AlignmentFlag.AlignLeft)
        if selected is not None:
            self.buttons[selected].setChecked(True)
        self.footer(
            "查询于 " + preview.checked + " · 以校方实时余量为准", "查看预约详情  →", self.open_slot
        )
        self.group.idClicked.connect(self.update_selection)
        self.update_selection()
        self.fold(False)

    def fold(self, opened):
        for i, line in enumerate(self.lines):
            line.setVisible(opened or i == self.initial)
        if len(self.lines) > 1:
            self.more.setText("收起时段" if opened else f"查看全部 {len(self.slots)} 个时段")

    def update_selection(self, *_):
        i = self.group.checkedId()
        state = self.slots[i].state if i >= 0 else "未选时段"
        self.badge.setText(("●  " if state == "可预约" else "") + state)
        self.badge.setProperty("available", state == "可预约")
        self.badge.style().unpolish(self.badge)
        self.badge.style().polish(self.badge)
        self.go.setText(
            "查看预约详情  →"
            if state == "可预约"
            else "核对场地余量  →"
            if i >= 0
            else "查看其他时段  →"
        )
        if i >= 0:
            self.initial = i // 3
        self.resize_labels()

    def resize_labels(self):
        for b, slot in zip(self.buttons, self.slots):
            text = slot.time.replace(" ", "").replace("-", " – " if self.width() > 510 else "–")
            if b.isChecked():
                text = "✓  " + text
            if not b.isEnabled():
                text += "  " + slot.state
            if self.width() < 520 and not b.isEnabled():
                text = text.replace("  ", "\n")
            b.setText(text)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.resize_labels()

    def open_slot(self):
        preview = self.preview
        i = self.group.checkedId()
        query = SportsQuery(
            campus=preview.campus,
            sport=preview.sport,
            mode=preview.mode,
            day=preview.day,
            time_range=self.slots[i].time if i >= 0 else None,
        )
        self.window().open_sports(query=query)


class ShuttleCard(Card):
    def __init__(self, preview):
        trip = " → ".join(filter(None, [preview.origin, preview.destination]))
        super().__init__(
            "bus",
            trip or "荔园小巴",
            " · ".join(filter(None, [CAMPUSES[preview.campus], preview.direction])),
        )
        self.head.addWidget(action("map-trifold", "实时地图", lambda: self.window().open_shuttle()))
        for name, stop, distance in preview.vehicles:
            row = QHBoxLayout()
            row.addWidget(label(name, 14, bold=True))
            row.addWidget(caption("下一站  " + stop if stop else "下一站未公布"), 1)
            if preview.origin and distance != "—":
                row.addWidget(label("距上车站 " + distance, 13, ACCENT))
            self.column.addLayout(row)
        if not preview.vehicles:
            self.column.addWidget(caption("暂时没有匹配的车辆定位"))
        if preview.origin:
            self.footer(
                "定位更新于 " + preview.checked,
                "到站提醒  →",
                lambda: self.window().open_shuttle(trip=preview),
            )
        else:
            self.column.addWidget(caption("定位更新于 " + preview.checked))


TASK_OPERATIONS = frozenset(
    (
        "list_tasks",
        "propose_tasks",
        "delete_tasks",
        "save_task",
        "reopen_task_draft",
        "resolve_task_target",
    )
)


def result_cards(events, *, table=False, source=False):
    """每个领域取最后一次有效的快照，操作后不复用之前的余量或清单。"""
    latest = {}
    for e in events:
        if e.tool in TASK_OPERATIONS:
            latest["tasks"] = e
        elif e.tool in (
            "query_sports_venues",
            "book_sports_venue",
            "cancel_sports_booking",
            "list_sports_bookings",
            "get_sports_rules",
        ):
            latest["sports"] = e
        elif e.tool.startswith(
            ("get_shuttle_", "watch_shuttle", "stop_shuttle_", "update_shuttle_")
        ):
            latest["shuttle"] = e
        elif e.tool in (
            "get_user_profile",
            "get_study_preferences",
            "search_memories",
            "propose_profile_update",
            "propose_preference_update",
            "propose_portrait_update",
        ):
            latest["memory"] = e
        elif e.tool in ("search_szu_notices", "get_notice_detail", "sync_szu_notices"):
            latest["notice"] = e
    links = {
        "memory": ("brain", "个人记忆", "查看与更正", "show_memory"),
        "notice": ("bell", "公文通", "打开收件箱", "open_inbox"),
        "shuttle": ("bus", "荔园小巴", "查看地图与提醒", "open_shuttle"),
        "sports": ("basketball", "体育场馆", "查看场馆", "open_sports"),
        "tasks": ("check-circle", "正在做", "管理待办", "show_tasks"),
    }
    for kind, e in latest.items():
        p = e.preview
        if e.status not in (
            "ok",
            "active",
            "watching",
            "saved",
            "stopped",
            "pending_payment",
            "booked",
            "cancelled_order",
            "existing_order",
            "unverified",
            "already_active",
            "partial",
            "inactive",
            "unchanged",
        ):
            continue
        if isinstance(p, TaskPreview) and p.items and not table:
            yield TaskList(p.items)
        elif isinstance(p, SportsPreview):
            yield SportsCard(p)
        elif isinstance(p, ShuttlePreview):
            yield ShuttleCard(p)
        elif not ((kind == "notice" and source) or (kind == "tasks" and table)):
            symbol, name, title, method = links[kind]
            card = Card(symbol, name)
            card.head.addWidget(
                action("", title + "  ↗", lambda _, c=card, m=method: getattr(c.window(), m)())
            )
            yield card
