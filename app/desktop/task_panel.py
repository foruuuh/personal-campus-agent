"""本机待办与版本详情。跨会话查看原话另行确认。"""

from datetime import date
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QSizePolicy,
    QTableWidgetItem,
    QVBoxLayout,
)

from app.desktop.dialogs import FieldForm, Panel, RecordTable, button
from app.desktop.menus import LineEdit, PlainEdit, TextBrowser
from app.desktop.rows import Row, install_rows
from app.desktop.task_card import DueEditor
from app.desktop.theme import ACCENT, DANGER, MUTED, icon, label, tip_text
from app.services.contracts import (
    PRIORITY,
    STATUS,
    StorageError,
    TaskConflict,
    TaskDraft,
    deadline,
    describe,
)


class TaskEditor(Panel):
    def __init__(self, parent, previous=None):
        super().__init__(parent, "编辑待办" if previous else "新建待办", "clipboard-text")
        self.board = parent.board
        self.previous = previous
        self.setMinimumWidth(510)
        form = FieldForm()
        self.topic = QComboBox()
        self.topic.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.topic.addItem("主聊天", None)
        for key, name in parent.topics.items():
            self.topic.addItem(name, key)
        topic_id = previous.data.topic_id if previous else self.board.scope.topic_id
        index = self.topic.findData(topic_id) if topic_id is not None else 0
        if index < 0:
            raise ValueError("请重新打开专题")
        self.topic.setCurrentIndex(index)
        self.topic.setEnabled(previous is None and self.board.scope.main)
        self.title_edit = LineEdit()
        self.title_edit.setPlaceholderText("例如，提交实验报告")
        self.title_edit.setMaxLength(100)
        self.status = QComboBox()
        for key, text in STATUS.items():
            self.status.addItem(text, key)
        self.priority = QComboBox()
        for key, text in PRIORITY.items():
            self.priority.addItem(text, key)
        self.priority.setCurrentIndex(self.priority.findData("medium"))
        self.due = LineEdit()
        self.due.setPlaceholderText("选填，如明天 18:00")
        self.due.setClearButtonEnabled(True)
        self.due_preview = label("", 12, ACCENT)
        self.due_preview.hide()
        self.due.textChanged.connect(self.preview_date)
        self.progress = LineEdit()
        self.progress.setPlaceholderText("记录已完成的部分或下一步")
        self.progress.setMaxLength(300)
        self.dependency = LineEdit()
        self.dependency.setPlaceholderText("例如，等待老师反馈")
        self.dependency.setMaxLength(160)
        if previous:
            data = previous.data
            self.title_edit.setText(data.title)
            self.status.setCurrentIndex(self.status.findData(data.status))
            self.priority.setCurrentIndex(self.priority.findData(data.priority))
            self.due.setText(data.due or "")
            self.progress.setText(data.progress)
            self.dependency.setText(data.dependency)
        form.add_field("待办名称", self.title_edit)
        deadline_row = QVBoxLayout()
        deadline_row.setSpacing(4)
        picker = QHBoxLayout()
        picker.setSpacing(8)
        picker.addWidget(self.due, 1)
        self.choose_date = button(picker, "选日期", self.pick_due)
        self.choose_date.setIcon(icon("calendar-blank"))
        deadline_row.addLayout(picker)
        deadline_row.addWidget(self.due_preview)
        self.due.setAccessibleName("截止时间")
        form.add_field("截止时间", deadline_row)
        form.add_field("优先级", self.priority)
        form.add_field("所属会话", self.topic)
        form.add_field("状态", self.status)
        self.title_edit.setAccessibleName("待办名称")
        self.priority.setAccessibleName("优先级")
        self.topic.setAccessibleName("所属会话")
        self.status.setAccessibleName("待办状态")
        form.add_field("当前进展", self.progress)
        form.add_field("前置事项", self.dependency)
        self.body.addLayout(form)
        if not previous:
            self.more_fields = button(self.body, "补充进展和前置事项", self.toggle_notes)
            self.more_fields.setCheckable(True)
            self.more_fields.setObjectName("disclosure")
            self.notes_form = form
            self.toggle_notes(False)
        self.info("主聊天和所属专题可见。")
        self.error = label("", 13, DANGER)
        self.error.setWordWrap(True)
        self.error.hide()
        self.body.addWidget(self.error)
        self.saved = None
        self.buttons("保存修改" if previous else "添加待办")
        self.title_edit.setFocus()

    def toggle_notes(self, expanded):
        for field in (self.progress, self.dependency):
            self.notes_form.setRowVisible(field, expanded)
        self.more_fields.setIcon(icon("caret-up" if expanded else "caret-down", ACCENT))
        action = "收起" if expanded else "补充"
        title = action + "进展和前置事项"
        if not expanded and (self.progress.text() or self.dependency.text()):
            title = "进展和前置事项 · 已填写"
        self.more_fields.setText(title)
        if self.isVisible():
            self.adjustSize()

    def pick_due(self):
        try:
            initial = deadline(self.due.text(), date.today())
        except (ValueError, OverflowError):
            initial = None
        picker = DueEditor(self, initial)
        if picker.exec() == QDialog.DialogCode.Accepted:
            self.due.setText(picker.value or "")
        picker.deleteLater()

    def preview_date(self, text):
        try:
            due = deadline(text, date.today())
        except (ValueError, OverflowError):
            due = None
        self.due_preview.setText(f"截止时间  {due}" if due else "")
        self.due_preview.setVisible(bool(due and text.strip() != due))

    def accept(self):
        try:
            due = deadline(self.due.text(), date.today())
            data = TaskDraft(
                title=self.title_edit.text(),
                topic_id=self.topic.currentData(),
                status=self.status.currentData(),
                priority=self.priority.currentData(),
                due=due,
                progress=self.progress.text(),
                dependency=self.dependency.text(),
            )
            self.saved = self.board.save(data, previous=self.previous)
        except TaskConflict as exc:
            self.error.setText(str(exc))
        except (ValueError, OverflowError):
            if not self.title_edit.text().strip():
                self.error.setText("请填写待办名称。")
                self.title_edit.setFocus()
            else:
                self.error.setText("请核对截止时间，或点击「选日期」。")
                self.due.setFocus()
        except StorageError:
            self.error.setText("未能保存待办，请稍后再试。")
        else:
            super().accept()
            return
        self.error.show()


def _due_label(value, today):
    if not value:
        return "未设截止时间"
    day, _, when = value.partition(" ")
    delta = (date.fromisoformat(day) - today).days
    stamp = {-1: "昨天", 0: "今天", 1: "明天", 2: "后天"}.get(delta)
    if not stamp:
        stamp = day.removeprefix(f"{today.year}-").replace("-", "/")
    return f"{stamp} {when}".strip()


def _task_row(task, due, late):
    data = task.data
    subtitle = f"{due}  ·  {task.topic or '主聊天'}"
    if not task.active:
        mark = "check-circle" if data.status == "done" else "minus-circle"
        return Row(data.title, subtitle, STATUS[data.status], mark, muted=True)
    if late:
        return Row(data.title, subtitle, "已逾期", "clock", "danger")
    doing = data.status == "doing"
    tag = "高优先级" if data.priority == "high" else "进行中" if doing else ""
    return Row(data.title, subtitle, tag, "hourglass" if doing else "calendar-blank",
               "accent" if tag else "muted")


class TaskPanel(Panel):
    def __init__(self, parent, *, selected=None):
        super().__init__(parent, "待办", "check-square")
        self.task = None
        self.service = getattr(parent, "service", None)
        self.reminders = button(self.top, "待办提醒", self.show_reminders)
        self.reminders.setIcon(icon("bell"))
        self.create = button(self.top, "新建待办", self.create_task)
        self.create.setObjectName("primary")
        self.create.setIcon(icon("plus", "inverse"))
        self.board = parent.page.session.board
        self.chat_id = parent.page.chat_id
        self.topics = {t.id: t.name for t in parent.history.topics()}
        self.resize(856, 540)
        self.setMinimumWidth(610)
        top = QHBoxLayout()
        top.setSpacing(8)
        self.filter = QComboBox()
        self.filter.setAccessibleName("待办状态")
        self.filter.setObjectName("organizerFilter")
        self.filter.addItems(["未完成", "已完成", "已取消", "全部"])
        self.filter.currentIndexChanged.connect(self.reload)
        self.scope_filter = QComboBox()
        self.scope_filter.setAccessibleName("所属会话")
        self.scope_filter.setObjectName("organizerFilter")
        if self.board.scope.main:
            self.scope_filter.addItem("全部专题与主聊天", -1)
            self.scope_filter.addItem("仅主聊天", None)
        for key, name in self.topics.items():
            if self.board.scope.main or key == self.board.scope.topic_id:
                self.scope_filter.addItem(name, key)
        self.scope_filter.currentIndexChanged.connect(self.reload)
        self.scope_filter.setMaximumWidth(190)
        top.addWidget(self.scope_filter)
        top.addWidget(self.filter)
        top.addStretch()
        self.search = LineEdit()
        self.search.setObjectName("taskSearch")
        self.search.setPlaceholderText("搜索待办或进展")
        self.search.setAccessibleName("搜索待办或进展")
        self.search.setClearButtonEnabled(True)
        self.search.setMaximumWidth(220)
        self.search.textChanged.connect(self.filter_items)
        top.addWidget(self.search, 1)
        self.body.addLayout(top)
        self.workspace = QFrame(objectName="taskWorkspace")
        self.split = QBoxLayout(QBoxLayout.Direction.LeftToRight, self.workspace)
        self.split.setContentsMargins(1, 1, 1, 1)
        self.split.setSpacing(0)
        self.table = RecordTable(
            ["待办", "归属", "截止", "优先级", "状态"],
            stretch=0,
            symbol="check-circle",
            empty="当前范围内暂无待办",
        )
        install_rows(self.table)
        self.table.setAccessibleName("待办列表")
        self.table.setMinimumHeight(142)
        self.split.addWidget(self.table, 9)
        self.inspector = QFrame(objectName="taskInspector")
        self.split.addWidget(self.inspector, 10)
        self.body.addWidget(self.workspace, 1)
        details = QVBoxLayout(self.inspector)
        details.setContentsMargins(20, 17, 18, 14)
        details.setSpacing(8)
        self.heading = label("", 12, MUTED)
        details.addWidget(self.heading)
        self.detail = TextBrowser()
        self.detail.document().setDocumentMargin(0)
        self.detail.setAccessibleName("待办详情")
        self.detail.setMinimumHeight(85)
        details.addWidget(self.detail, 1)
        details.addWidget(QFrame(objectName="line"))
        source = QHBoxLayout()
        self.source_note = label("", 12, MUTED)
        self.source_note.setWordWrap(True)
        source.addWidget(self.source_note, 1)
        self.versions = QComboBox()
        self.versions.setAccessibleName("变更记录")
        self.versions.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.versions.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.versions.setObjectName("organizerSource")
        self.versions.currentIndexChanged.connect(self.show_version)
        source.addWidget(self.versions, 1)
        self.original = button(source, "查看原话", self.view_original)
        self.original.setObjectName("organizerLink")
        details.addLayout(source)
        controls = QHBoxLayout()
        self.count = label("", 12, MUTED)
        controls.addWidget(self.count)
        controls.addStretch()
        self.remove = button(controls, "删除待办", self.remove_task)
        self.remove.setObjectName("forget")
        self.edit = button(controls, "编辑待办", self.edit_task)
        self.edit.setIcon(icon("pencil-simple"))
        self.complete = button(controls, "标为完成", self.complete_task)
        self.complete.setIcon(icon("check-circle", ACCENT))
        button(controls, "关闭", self.accept)
        self.body.addLayout(controls)
        self.table.currentCellChanged.connect(self.select_task)
        self.table.cellDoubleClicked.connect(self.edit_task)
        self.reload(selected=selected)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = event.size().width() < 730
        self.split.setDirection(
            QBoxLayout.Direction.TopToBottom if compact else QBoxLayout.Direction.LeftToRight
        )
        if self.inspector.property("stacked") != compact:
            self.inspector.setProperty("stacked", compact)
            self.inspector.style().unpolish(self.inspector)
            self.inspector.style().polish(self.inspector)

    def reload(self, *_, selected=None):
        try:
            self.all_items = self.board.list_tasks(
                self.scope_filter.currentData(),
                ("active", "done", "cancelled", "all")[self.filter.currentIndex()],
            )
        except StorageError:
            QMessageBox.warning(self, "读取失败", "暂时不能读取待办，请重新打开。")
            self.reject()
            return
        if selected is not None and self.search.text():
            self.search.blockSignals(True)
            self.search.clear()
            self.search.blockSignals(False)
        self.filter_items(selected=selected)

    def filter_items(self, *_, selected=None):
        term = self.search.text().strip().casefold()
        self.items = [
            t for t in self.all_items
            if not term or term in t.data.title.casefold() or term in t.data.progress.casefold()
        ]
        self.table.placeholder.setText("没有匹配的待办" if term else "当前范围内暂无待办")
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        current = 0 if selected is None else -1
        overdue = 0
        today = date.today()
        for i, t in enumerate(self.items):
            if t.id == selected:
                current = i
            due = _due_label(t.data.due, today)
            late = t.overdue(today)
            overdue += late
            fields = (t.data.title, t.topic or "主聊天", due,
                      PRIORITY[t.data.priority], STATUS[t.data.status])
            for j, value in enumerate(fields):
                cell = QTableWidgetItem(value)
                if j == 0:
                    row = _task_row(t, due, late)
                    cell.setData(Qt.ItemDataRole.UserRole, row)
                    summary = " · ".join(fields) + (" · 已逾期" if late else "")
                    cell.setData(Qt.ItemDataRole.AccessibleTextRole, summary)
                    cell.setToolTip(tip_text(summary))
                self.table.setItem(i, j, cell)
        summary = f"{len(self.items)} 项匹配" if term else f"{len(self.items)} 项待办"
        self.count.setText(f"{summary}  ·  {overdue} 项逾期" if overdue else summary)
        self.table.setCurrentCell(current, 0)
        self.table.blockSignals(False)
        self.select_task(self.table.currentRow())
        if self.task:
            self.table.scrollToItem(self.table.currentItem())

    def select_task(self, row):
        self.task = self.items[row] if row >= 0 else None
        self.versions.clear()
        self.detail.clear()
        self.original.setEnabled(False)
        self.edit.setEnabled(False)
        self.complete.setEnabled(False)
        self.remove.setEnabled(False)
        self.inspector.setVisible(self.task is not None)
        for action in (self.edit, self.complete, self.remove, self.original):
            action.hide()
        self.source_note.clear()
        self.versions.hide()
        if self.task is None:
            return
        try:
            self.history = self.board.revisions(self.task.id)
        except StorageError:
            self.heading.setText("记录不可用")
            self.detail.setPlainText("未能读取变更记录，请重新打开。")
            return
        if not self.history:
            self.heading.setText("待办已变化")
            self.detail.setPlainText("请重新打开待办列表。")
            return
        self.versions.setVisible(len(self.history) > 1)
        self.source_note.setVisible(len(self.history) == 1)
        for revision in self.history:
            when = revision.recorded
            origin = "本机编辑" if revision.origin == "manual" else "聊天中更新"
            if revision.turn_id:
                origin += f" · 问答 #{revision.turn_id}"
            elif revision.archived_at:
                origin += " · 原会话已删除"
            version = "当前版本" if revision == self.history[0] else f"版本 {revision.version}"
            if len(self.history) == 1:
                self.source_note.setText(f"{origin}  ·  {when}")
            self.versions.addItem(f"{version}  ·  {when}  ·  {origin}")

    def show_version(self, index):
        if index < 0:
            return
        self.versions.setToolTip(f"待办 #{self.task.id}  ·  {self.versions.currentText()}")
        t = self.history[index]
        data = t.data
        self.heading.setText(("历史版本  ·  " if index else "") + STATUS[data.status]
                             + "  ·  " + PRIORITY[data.priority])
        parts = [f'<div style="font-size:18px;font-weight:600">{escape(data.title)}</div>']
        for key, text in (("截止时间", data.due or "未设置"),
                          ("所属会话", t.topic or "主聊天"),
                          ("当前进展", data.progress), ("前置事项", data.dependency)):
            if text:
                parts.append(
                    f'<p style="margin:14px 0 3px;font-size:12px">{key}</p>'
                    f'<div>{escape(text)}</div>'
                )
        self.detail.setHtml("".join(parts))
        self.original.setVisible(bool(t.turn_id))
        self.original.setEnabled(bool(t.turn_id))
        self.edit.setVisible(index == 0)
        self.edit.setEnabled(index == 0)
        self.complete.setVisible(index == 0 and t.active)
        self.remove.setVisible(index == 0 and t.active)
        self.complete.setEnabled(index == 0 and t.active)
        self.remove.setEnabled(index == 0 and t.active)

    def show_reminders(self):
        self.parent().task_alerts.open(self)
        self.reload()

    def create_task(self):
        self.open_editor(None)

    def edit_task(self):
        if self.task and self.edit.isEnabled():
            self.open_editor(self.task)

    def open_editor(self, previous, complete=False):
        try:
            dialog = TaskEditor(self, previous)
        except ValueError:
            QMessageBox.warning(self, "专题不可用", "请重新打开待办窗口。")
            return
        if complete:
            dialog.status.setCurrentIndex(dialog.status.findData("done"))
        if not previous and self.scope_filter.currentData() not in (-1, None):
            dialog.topic.setCurrentIndex(dialog.topic.findData(self.scope_filter.currentData()))
        ok = dialog.exec() == QDialog.DialogCode.Accepted
        saved = dialog.saved if ok else previous
        dialog.deleteLater()
        if ok:
            self.filter.blockSignals(True)
            self.filter.setCurrentIndex(
                0 if saved.active else 1 if saved.data.status == "done" else 2
            )
            self.filter.blockSignals(False)
            if self.scope_filter.currentData() not in (-1, saved.data.topic_id):
                self.scope_filter.setCurrentIndex(0)
        self.reload(selected=saved.id if saved else None)

    def complete_task(self):
        self.open_editor(self.task, complete=True)

    def remove_task(self):
        task = self.task
        if not task or not task.active or not self.remove.isEnabled():
            return
        dialog = Panel(self, "删除待办", "trash")
        dialog.info(describe(task.data, task.topic))
        dialog.info("删除后移至「已取消」。如需恢复，点「编辑待办」修改状态。")
        dialog.buttons("确认删除", danger=True)
        approved = dialog.exec() == QDialog.DialogCode.Accepted
        dialog.deleteLater()
        if not approved:
            return
        try:
            self.board.cancel_tasks((task,))
        except TaskConflict as exc:
            QMessageBox.warning(self, "待办已变化", str(exc))
        except StorageError:
            QMessageBox.warning(self, "删除失败", "未能修改待办，请稍后再试。")
        self.reload()

    def view_original(self):
        def approve(prompt):
            dialog = Panel(self, "查看待办原话", "shield-check")
            dialog.info(prompt)
            dialog.buttons("允许查看")
            ok = dialog.exec() == QDialog.DialogCode.Accepted
            dialog.deleteLater()
            return ok

        try:
            question = self.board.read_source(
                self.history[self.versions.currentIndex()],
                approve,
                current_chat=self.chat_id,
            )
        except (StorageError, LookupError):
            QMessageBox.warning(self, "原话不可用", "原话已删除或暂时无法读取。")
            return
        if question is not None:
            dialog = Panel(self, "我的原话", "chat-text")
            view = PlainEdit(question)
            view.setReadOnly(True)
            view.setObjectName("record")
            dialog.body.addWidget(view)
            dialog.buttons()
            dialog.exec()
            dialog.deleteLater()
