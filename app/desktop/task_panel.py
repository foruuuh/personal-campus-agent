"""本机进展管理。任务表只展示已提交状态，查看聊天原话另行确认。"""

from datetime import date

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidgetItem,
)
from sqlalchemy.exc import SQLAlchemyError

from app.db.tasks import STATUS, TaskConflict, TaskDraft, deadline, describe
from app.desktop.dialogs import Panel, RecordTable
from app.desktop.widgets import ACCENT, label


class TaskEditor(Panel):
    def __init__(self, parent, previous=None):
        super().__init__(parent, "更新进展" if previous else "新建任务", "clipboard-text")
        self.board = parent.board
        self.previous = previous
        self.setMinimumWidth(510)
        form = QFormLayout()
        form.setSpacing(10)
        self.topic = QComboBox()
        self.topic.addItem("主聊天", None)
        for key, name in parent.topics.items():
            self.topic.addItem(name, key)
        topic_id = previous.data.topic_id if previous else self.board.scope.topic_id
        index = self.topic.findData(topic_id) if topic_id is not None else 0
        if index < 0:
            raise ValueError("请重新打开专题")
        self.topic.setCurrentIndex(index)
        self.topic.setEnabled(previous is None and self.board.scope.main)
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("例如  提交消融实验报告")
        self.title_edit.setMaxLength(100)
        self.status = QComboBox()
        for key, text in STATUS.items():
            self.status.addItem(text, key)
        self.due = QLineEdit()
        self.due.setPlaceholderText("选填  周五、下周一 18:00 或 YYYY-MM-DD")
        self.progress = QLineEdit()
        self.progress.setPlaceholderText("例如  增强组已跑完，还差结果分析")
        self.progress.setMaxLength(300)
        self.dependency = QLineEdit()
        self.dependency.setPlaceholderText("选填  例如等待老师反馈")
        self.dependency.setMaxLength(160)
        if previous:
            data = previous.data
            self.title_edit.setText(data.title)
            self.status.setCurrentIndex(self.status.findData(data.status))
            self.due.setText(data.due or "")
            self.progress.setText(data.progress)
            self.dependency.setText(data.dependency)
        for name, widget in (
            ("归属", self.topic),
            ("任务", self.title_edit),
            ("状态", self.status),
            ("截止", self.due),
            ("进展", self.progress),
            ("前置事项", self.dependency),
        ):
            form.addRow(name, widget)
        self.body.addLayout(form)
        self.info(
            "确认后主聊天和所属专题可见这些字段。旧版本也会在本机保留。不会创建提醒或代为提交。"
        )
        self.error = label("", 13, "#a3422e")
        self.error.setWordWrap(True)
        self.error.hide()
        self.body.addWidget(self.error)
        self.saved = None
        self.buttons("确认保存")
        self.title_edit.setFocus()

    def accept(self):
        try:
            due = deadline(self.due.text(), date.today())
            if due and self.due.text().strip() != due:
                self.due.setText(due)
                self.error.setText("已换算为具体日期，请核对后再次确认保存。")
                self.error.show()
                return
            data = TaskDraft(
                title=self.title_edit.text(),
                topic_id=self.topic.currentData(),
                status=self.status.currentData(),
                due=due,
                progress=self.progress.text(),
                dependency=self.dependency.text(),
            )
            self.saved = self.board.save(data, previous=self.previous)
        except TaskConflict as exc:
            self.error.setText(str(exc))
        except (ValueError, OverflowError):
            self.error.setText("请填写任务名称，核对日期和时间，如 2027-01-15 18:00。")
        except SQLAlchemyError:
            self.error.setText("未能保存本机任务，请稍后再试。")
        else:
            super().accept()
            return
        self.error.show()


class TaskPanel(Panel):
    def __init__(self, parent):
        super().__init__(parent, "正在做", "check-square")
        self.board = parent.page.memory.board
        self.topics = {t.id: t.name for t in parent.history.topics()}
        self.resize(748, 625)
        self.setMinimumWidth(610)
        top = QHBoxLayout()
        self.filter = QComboBox()
        self.filter.addItems(["未完成", "已完成", "已取消", "全部"])
        self.filter.currentIndexChanged.connect(self.reload)
        self.scope_filter = QComboBox()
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
        self.create = self.action(top, "新建任务", self.create_task)
        self.create.setObjectName("primary")
        self.body.addLayout(top)
        self.table = RecordTable(
            ["任务", "归属", "截止", "状态"],
            stretch=0,
            symbol="check-circle",
            empty="当前范围没有任务",
        )
        self.table.setMinimumHeight(125)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(1, 116)
        self.body.addWidget(self.table, 1)
        self.heading = label("", 14, ACCENT, bold=True)
        self.body.addWidget(self.heading)
        source = QHBoxLayout()
        self.versions = QComboBox()
        self.versions.currentIndexChanged.connect(self.show_version)
        source.addWidget(self.versions, 1)
        self.original = self.action(source, "查看原话", self.view_original)
        self.body.addLayout(source)
        self.detail = QPlainTextEdit()
        self.detail.setObjectName("record")
        self.detail.setReadOnly(True)
        self.detail.setFixedHeight(117)
        self.body.addWidget(self.detail)
        controls = QHBoxLayout()
        self.edit = self.action(controls, "更新进展", self.edit_task)
        self.complete = self.action(controls, "标为完成", self.complete_task)
        controls.addStretch()
        self.action(controls, "关闭", self.accept)
        self.body.addLayout(controls)
        self.table.currentCellChanged.connect(self.select_task)
        self.table.cellDoubleClicked.connect(self.edit_task)
        self.reload()

    def action(self, row, text, callback):
        button = QPushButton(text)
        button.setAutoDefault(False)
        button.clicked.connect(callback)
        row.addWidget(button)
        return button

    def reload(self, *_, selected=None):
        try:
            items = self.board.tasks(include_closed=True)
        except SQLAlchemyError:
            QMessageBox.warning(self, "读取失败", "暂时不能读取任务，请重新打开。")
            self.reject()
            return
        scope = self.scope_filter.currentData()
        self.items = [
            t
            for t in items
            if (scope == -1 or t.data.topic_id == scope)
            and (t.active, t.data.status == "done", t.data.status == "cancelled", True)[
                self.filter.currentIndex()
            ]
        ]
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        current = 0
        for i, t in enumerate(self.items):
            if t.id == selected:
                current = i
            due = t.data.due or "未设置"
            if t.active and t.data.due and t.data.due[:10] < date.today().isoformat():
                due += " · 逾期"
            for j, value in enumerate(
                (t.data.title, t.topic or "主聊天", due, STATUS[t.data.status])
            ):
                self.table.setItem(i, j, QTableWidgetItem(value))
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
        for item in (
            self.heading,
            self.versions,
            self.original,
            self.detail,
            self.edit,
            self.complete,
        ):
            item.setVisible(self.task is not None)
        if self.task is None:
            return
        try:
            self.history = self.board.revisions(self.task.id)
        except SQLAlchemyError:
            self.heading.setText("未能读取任务版本，请重新打开。")
            return
        self.heading.setText(f"任务 #{self.task.id}  ·  变更记录")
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
        t = self.history[index]
        self.detail.setPlainText(describe(t.data, t.topic))
        self.original.setEnabled(bool(t.turn_id))
        self.edit.setEnabled(index == 0)
        self.complete.setEnabled(index == 0 and t.active)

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
                self.history[self.versions.currentIndex()], approve, for_model=False
            )
        except (SQLAlchemyError, LookupError):
            QMessageBox.warning(self, "原话不可用", "原话已删除或暂时无法读取。")
            return
        if question is not None:
            dialog = Panel(self, "我的原话", "chat-text")
            view = QPlainTextEdit(question)
            view.setReadOnly(True)
            view.setObjectName("record")
            dialog.body.addWidget(view)
            dialog.buttons()
            dialog.exec()
            dialog.deleteLater()
