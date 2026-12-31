"""本机进展管理。任务表只展示已提交状态，跨会话查看聊天原话另行确认。"""

from datetime import date

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QTableWidgetItem,
    QVBoxLayout,
)

from app.desktop.dialogs import Panel, RecordTable, button
from app.desktop.menus import LineEdit, PlainEdit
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
        super().__init__(parent, "更新进展" if previous else "新建任务", "clipboard-text")
        self.board = parent.board
        self.previous = previous
        self.setMinimumWidth(510)
        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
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
        self.due.setPlaceholderText("周五、下周一 18:00 或 YYYY-MM-DD")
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
        form.addRow("任务名称", self.title_edit)
        form.addRow("所属会话", self.topic)
        status = QHBoxLayout()
        for title, field in (("状态", self.status), ("优先级", self.priority)):
            field.setAccessibleName(title)
            status.addWidget(field, 1)
        form.addRow("任务状态", status)
        deadline_row = QVBoxLayout()
        deadline_row.setSpacing(4)
        deadline_row.addWidget(self.due)
        deadline_row.addWidget(self.due_preview)
        self.due.setAccessibleName("截止时间")
        form.addRow("截止时间", deadline_row)
        form.addRow("当前进展", self.progress)
        form.addRow("前置事项", self.dependency)
        self.body.addLayout(form)
        self.info("主聊天和所属专题可见。版本存于本机，到期通知遵循提醒设置。")
        self.error = label("", 13, DANGER)
        self.error.setWordWrap(True)
        self.error.hide()
        self.body.addWidget(self.error)
        self.saved = None
        self.buttons("确认保存")
        self.title_edit.setFocus()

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
            self.error.setText("请填写任务名称，核对日期和时间，如 2027-01-15 18:00。")
        except StorageError:
            self.error.setText("未能保存本机任务，请稍后再试。")
        else:
            super().accept()
            return
        self.error.show()


class TaskPanel(Panel):
    def __init__(self, parent):
        super().__init__(parent, "正在做", "check-square")
        self.service = getattr(parent, "service", None)
        self.reminders = button(self.top, "待办提醒", self.show_reminders)
        self.reminders.setIcon(icon("bell"))
        self.create = button(self.top, "新建任务", self.create_task)
        self.create.setObjectName("primary")
        self.create.setIcon(icon("plus", "inverse"))
        self.board = parent.page.session.board
        self.chat_id = parent.page.chat_id
        self.topics = {t.id: t.name for t in parent.history.topics()}
        self.resize(764, 594)
        self.setMinimumWidth(610)
        top = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.setAccessibleName("任务状态")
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
        self.scope_filter.setMaximumWidth(230)
        top.addWidget(self.scope_filter)
        top.addWidget(self.filter)
        top.addStretch()
        self.count = label("", 13, MUTED)
        top.addWidget(self.count)
        self.body.addLayout(top)
        self.table = RecordTable(
            ["任务", "归属", "截止", "优先级", "状态"],
            stretch=0,
            symbol="check-circle",
            empty="这个范围内暂无任务",
        )
        self.table.setAccessibleName("任务列表")
        self.table.setMinimumHeight(125)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(1, 96)
        self.body.addWidget(self.table, 1)
        source = QHBoxLayout()
        self.heading = label("", 13, bold=True)
        source.addWidget(self.heading)
        self.versions = QComboBox()
        self.versions.setAccessibleName("变更记录")
        self.versions.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.versions.setObjectName("organizerSource")
        self.versions.currentIndexChanged.connect(self.show_version)
        source.addWidget(self.versions, 1)
        self.original = button(source, "查看原话", self.view_original)
        self.body.addLayout(source)
        self.detail = PlainEdit()
        self.detail.setObjectName("record")
        self.detail.setReadOnly(True)
        self.detail.setAccessibleName("任务详情")
        self.detail.setFixedHeight(116)
        self.body.addWidget(self.detail)
        controls = QHBoxLayout()
        self.remove = button(controls, "删除待办", self.remove_task)
        self.remove.setObjectName("forget")
        controls.addStretch()
        self.edit = button(controls, "更新进展", self.edit_task)
        self.edit.setIcon(icon("pencil-simple"))
        self.complete = button(controls, "标为完成", self.complete_task)
        self.complete.setIcon(icon("check-circle", ACCENT))
        button(controls, "关闭", self.accept)
        self.body.addLayout(controls)
        self.table.currentCellChanged.connect(self.select_task)
        self.table.cellDoubleClicked.connect(self.edit_task)
        self.reload()

    def reload(self, *_, selected=None):
        try:
            self.items = self.board.list_tasks(
                self.scope_filter.currentData(),
                ("active", "done", "cancelled", "all")[self.filter.currentIndex()],
            )
        except StorageError:
            QMessageBox.warning(self, "读取失败", "暂时不能读取任务，请重新打开。")
            self.reject()
            return
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        current = 0
        overdue = 0
        today = date.today()
        for i, t in enumerate(self.items):
            if t.id == selected:
                current = i
            due = (
                t.data.due.removeprefix(f"{today.year}-").replace("-", "/")
                if t.data.due
                else "未设置"
            )
            if t.overdue(today):
                overdue += 1
                due += " · 逾期"
            for j, value in enumerate(
                (
                    t.data.title,
                    t.topic or "主聊天",
                    due,
                    PRIORITY[t.data.priority],
                    STATUS[t.data.status],
                )
            ):
                cell = QTableWidgetItem(value)
                cell.setToolTip(tip_text(value))
                self.table.setItem(i, j, cell)
        summary = f"{len(self.items)} 项任务"
        self.count.setText(f"{summary}  ·  {overdue} 项逾期" if overdue else summary)
        self.table.setCurrentCell(current, 0)
        self.table.blockSignals(False)
        self.select_task(self.table.currentRow())

    def select_task(self, row):
        self.task = self.items[row] if row >= 0 else None
        self.versions.clear()
        self.detail.clear()
        self.original.setEnabled(False)
        self.edit.setEnabled(False)
        self.complete.setEnabled(False)
        self.remove.setEnabled(False)
        for item in (
            self.heading,
            self.versions,
            self.original,
            self.detail,
            self.edit,
            self.complete,
            self.remove,
        ):
            item.setVisible(self.task is not None)
        if self.task is None:
            return
        try:
            self.history = self.board.revisions(self.task.id)
        except StorageError:
            self.heading.setText("记录不可用")
            self.detail.setPlainText("未能读取任务版本，请重新打开。")
            return
        self.heading.setText("变更记录")
        for revision in self.history:
            when = revision.recorded
            origin = "本机编辑" if revision.origin == "manual" else "聊天确认"
            if revision.turn_id:
                origin += f" · 问答 #{revision.turn_id}"
            elif revision.archived_at:
                origin += " · 原会话已删除"
            self.versions.addItem(f"版本 {revision.version}  ·  {when}  ·  {origin}")

    def show_version(self, index):
        if index < 0:
            return
        self.versions.setToolTip(f"任务 #{self.task.id}  ·  {self.versions.currentText()}")
        t = self.history[index]
        self.detail.setPlainText(describe(t.data, t.topic))
        self.original.setEnabled(bool(t.turn_id))
        self.edit.setEnabled(index == 0)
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
            QMessageBox.warning(self, "专题不可用", "请重新打开任务窗口。")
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
        dialog.info("将移至「已取消」，可以通过「更新进展」恢复。")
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
            QMessageBox.warning(self, "删除失败", "未能修改本机任务，请稍后再试。")
        self.reload()

    def view_original(self):
        def approve(prompt):
            dialog = Panel(self, "查看任务原话", "shield-check")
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
