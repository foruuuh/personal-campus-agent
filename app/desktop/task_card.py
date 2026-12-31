"""聊天中的待办确认卡片。编辑过程只操作内存草稿，交给工作线程统一提交。"""

from datetime import date

from PySide6.QtCore import QDate, QLocale, QSize, Qt, QTime, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QDateEdit,
    QDialog,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QTimeEdit,
    QVBoxLayout,
)

from app.desktop.menus import LineEdit, Menu, use_step_menu
from app.desktop.dialogs import Panel
from app.desktop.theme import (
    ACCENT,
    DANGER,
    INK,
    MUTED,
    glyph,
    icon,
    label,
    style_calendar,
    tip_text,
)
from app.desktop.widgets import button
from app.services.contracts import PRIORITY, PausedTasks, TaskDraft, TaskEdit, TaskReview, title_key


def due_label(value: str | None) -> str:
    if not value:
        return "未设日期"
    day, _, clock = value.partition(" ")
    d = date.fromisoformat(day)
    stamp = d.strftime("%m/%d" if d.year == date.today().year else "%Y/%m/%d")
    return f"{stamp} 周{'一二三四五六日'[d.weekday()]} · {clock or '全天'}"


class DueEditor(Panel):
    def __init__(self, parent, due):
        super().__init__(parent, "调整截止时间", "calendar-blank")
        self.value = due
        day, _, clock = (due or "").partition(" ")
        self.day = QDateEdit()
        self.day.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        self.day.setLocale(QLocale("zh_CN"))
        self.day.setCalendarPopup(True)
        style_calendar(self.day.calendarWidget())
        self.day.setDisplayFormat("yyyy/MM/dd  ddd")
        self.day.setDate(QDate.fromString(day, "yyyy-MM-dd") if day else QDate.currentDate())
        self.day.setAccessibleName("截止日期")
        self.time = QTimeEdit()
        self.time.setDisplayFormat("HH:mm")
        self.time.setTime(QTime.fromString(clock, "HH:mm") if clock else QTime(9, 0))
        self.time.setAccessibleName("截止时间")
        use_step_menu(self.day)
        use_step_menu(self.time)
        self.all_day = QCheckBox("全天")
        self.all_day.toggled.connect(self.time.setDisabled)
        self.all_day.setChecked(not clock)
        line = QHBoxLayout()
        line.addWidget(self.day, 1)
        line.addWidget(self.time)
        line.addWidget(self.all_day)
        self.body.addLayout(line)
        actions = QHBoxLayout()
        for title, slot in (
            ("不设日期", self.clear_due),
            ("取消", self.reject),
            ("确定", self.apply_due),
        ):
            btn = QPushButton(title)
            btn.setAutoDefault(False)
            btn.clicked.connect(slot)
            actions.addWidget(btn)
            if title == "不设日期":
                actions.addStretch()
            elif title == "确定":
                btn.setObjectName("primary")
        self.body.addLayout(actions)

    def clear_due(self):
        self.value = None
        self.accept()

    def apply_due(self):
        self.value = self.day.date().toString("yyyy-MM-dd")
        if not self.all_day.isChecked():
            self.value += " " + self.time.time().toString("HH:mm")
        self.accept()


class TodoRow(QFrame):
    changed = Signal()

    def __init__(self, draft: TaskDraft, edit: TaskEdit | None = None):
        super().__init__()
        self.setObjectName("todoRow")
        self.draft = draft
        values = edit or draft
        self.due = values.due
        layout = QHBoxLayout(self)
        layout.setContentsMargins(17, 10, 14, 10)
        layout.setSpacing(10)
        self.check = QPushButton()
        self.check.setObjectName("todoCheck")
        self.check.setCheckable(True)
        self.check.setIconSize(QSize(14, 14))
        self.check.setFixedSize(19, 19)
        self.check.setCursor(Qt.CursorShape.PointingHandCursor)
        self.check.setAccessibleName("选择待办 " + values.title)
        layout.addWidget(self.check)
        self.title = LineEdit(values.title)
        self.title.setObjectName("todoTitle")
        self.title.setMaxLength(100)
        self.title.setReadOnly(True)
        self.title.setAccessibleName("待办标题")
        self.title.setCursorPosition(0)
        self.title.setToolTip(tip_text(values.title))
        self.title.setMinimumWidth(40)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.title.textChanged.connect(lambda text: self.title.setToolTip(tip_text(text)))
        self.title.textChanged.connect(lambda text: self.changed.emit())
        self.title.returnPressed.connect(lambda: self.edit_title(False))
        layout.addWidget(self.title, 1)
        self.date_button = button(
            "caret-down",
            due_label(self.due),
            "调整截止时间",
            self.edit_due,
            role="todoDate",
            color=MUTED,
            size=13,
        )
        self.date_button.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        layout.addWidget(self.date_button)
        self.level = QPushButton()
        self.level.setObjectName("todoLevel")
        self.level.setCursor(Qt.CursorShape.PointingHandCursor)
        self.level.setToolTip("更改优先级")
        menu = Menu(self.level)
        for key, name in PRIORITY.items():
            choice = menu.item(
                name, "flag", lambda checked=False, value=key: self.set_priority(value)
            )
            choice.setData(key)
        self.level.setMenu(menu)
        self.set_priority(values.priority)
        layout.addWidget(self.level)
        self.pencil = button(
            "pencil-simple", "", "编辑标题", self.toggle_title, color=MUTED, size=18
        )
        self.pencil.setFixedSize(27, 27)
        layout.addWidget(self.pencil)
        self.check.toggled.connect(self.select)
        self.check.setChecked(edit is None or edit.checked)
        if not self.check.isChecked():
            self.select(False)

    def select(self, selected):
        self.check.setIcon(icon("check-bold", "white" if selected else "transparent"))
        for item in (self.title, self.level, self.date_button, self.pencil):
            item.setEnabled(selected)
        self.changed.emit()

    def toggle_title(self):
        self.edit_title(self.title.isReadOnly())
        if not self.title.isReadOnly():
            self.title.setFocus()
            self.title.selectAll()

    def edit_title(self, edit: bool):
        self.title.setReadOnly(not edit)
        self.pencil.setIcon(icon("check" if edit else "pencil-simple", ACCENT if edit else MUTED))
        self.pencil.setToolTip("完成编辑" if edit else "编辑标题")
        self.title.style().unpolish(self.title)
        self.title.style().polish(self.title)
        if not edit:
            self.title.setCursorPosition(0)

    def set_priority(self, value):
        self.priority = value
        self.level.setText(PRIORITY[value])
        self.level.setProperty("priority", value)
        for action in self.level.menu().actions():
            selected = action.data() == value
            action.setIcon(
                icon("check-bold" if selected else "flag", ACCENT if selected else MUTED)
            )
        self.level.style().unpolish(self.level)
        self.level.style().polish(self.level)

    def edit_due(self):
        editor = DueEditor(self, self.due)
        if editor.exec() == QDialog.DialogCode.Accepted:
            self.due = editor.value
            self.date_button.setText(due_label(self.due) + "  ")
            self.date_button.setAccessibleName("截止时间 " + due_label(self.due))
        editor.deleteLater()

    def snapshot(self) -> TaskEdit:
        return TaskEdit(self.title.text(), self.due, self.priority, self.check.isChecked())

    def value(self) -> TaskDraft:
        return TaskDraft(
            title=self.title.text(),
            due=self.due,
            priority=self.priority,
            topic_id=self.draft.topic_id,
        )


class TaskCard(QFrame):
    decided = Signal(object)

    def __init__(self, review: TaskReview):
        super().__init__()
        self.setObjectName("taskCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.existing = review.existing
        self.closed = False
        stack = QVBoxLayout(self)
        stack.setContentsMargins(1, 1, 1, 1)
        stack.setSpacing(0)
        head = QFrame(objectName="scheduleHead")
        top = QHBoxLayout(head)
        top.setContentsMargins(17, 12, 17, 12)
        top.setSpacing(9)
        top.addWidget(glyph("clipboard-text", INK, 21))
        top.addWidget(label(f"待确认待办 · {len(review.drafts)} 项", 16, bold=True))
        top.addStretch()
        tag = label("待你确认", 13, bold=True, role="badge")
        top.addWidget(tag)
        stack.addWidget(head)
        self.rows = []
        edits = review.paused.edits if review.paused else ()
        for i, draft in enumerate(review.drafts):
            row = TodoRow(draft, edits[i] if edits else None)
            row.changed.connect(self.refresh)
            self.rows.append(row)
            stack.addWidget(row)
        self.error = label("", 13, DANGER)
        self.error.setContentsMargins(17, 8, 12, 0)
        self.error.setWordWrap(True)
        self.error.hide()
        stack.addWidget(self.error)
        footer = QHBoxLayout()
        footer.setContentsMargins(17, 12, 17, 12)
        footer.setSpacing(8)
        self.tip = label("可取消勾选，点击时间或优先级调整", 13, MUTED)
        footer.addWidget(self.tip)
        footer.addStretch()
        self.cancel = QPushButton("暂不添加")
        self.cancel.setObjectName("todoCancel")
        self.cancel.clicked.connect(lambda: self.submit(False))
        self.edit = QPushButton("编辑")
        self.edit.setObjectName("todoEdit")
        self.edit.setCheckable(True)
        self.edit.toggled.connect(self.edit_titles)
        self.confirm = QPushButton()
        self.confirm.setObjectName("primary")
        self.confirm.clicked.connect(lambda: self.submit(True))
        for btn in (self.cancel, self.edit, self.confirm):
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            btn.setMinimumHeight(34)
            footer.addWidget(btn)
        stack.addLayout(footer)
        self.refresh()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.tip.setVisible(self.width() >= 550)

    def edit_titles(self, edit):
        self.edit.setText("完成" if edit else "编辑")
        for row in self.rows:
            row.edit_title(edit)
        if edit:
            for row in self.rows:
                if row.check.isChecked():
                    row.title.setFocus()
                    row.title.selectAll()
                    break

    def refresh(self):
        selected = [r for r in self.rows if r.check.isChecked()]
        self.confirm.setText(f"确认添加 ({len(selected)})")
        error = ""
        seen = set()
        for row in selected:
            key = title_key(row.title.text())
            if not key or not row.title.text().isprintable():
                error = "请填写单行待办标题。"
            elif key in seen:
                error = "有重复的待办，请修改标题或取消勾选。"
            elif key in self.existing:
                error = "「待办」中已有同名待办，请修改标题或取消勾选。"
            seen.add(key)
        self.error.setText(error)
        self.error.setVisible(bool(error))
        self.confirm.setEnabled(bool(selected) and not error and not self.closed)

    def submit(self, save):
        if self.closed or (save and not self.confirm.isEnabled()):
            return
        if save:
            chosen = tuple(row.value() for row in self.rows if row.check.isChecked())
        else:
            chosen = PausedTasks(
                tuple(row.draft for row in self.rows), tuple(row.snapshot() for row in self.rows)
            )
        self.closed = True
        self.setDisabled(True)
        self.decided.emit(chosen)
