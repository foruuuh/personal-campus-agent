"""用户主动打开的提醒清单。查看、选中和关窗都不会更改待办。"""

from dataclasses import replace
from datetime import datetime, timedelta

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QTableWidgetItem,
)

from app.desktop.dialogs import FieldForm, Panel, RecordTable, button, choices
from app.desktop.menus import PlainEdit
from app.desktop.rows import Row, install_rows
from app.desktop.task_card import DueEditor, due_label
from app.desktop.theme import ACCENT, DANGER, MUTED, icon, label, tint, tip_text
from app.services.contracts import StorageError, TaskConflict


def lead_label(minutes):
    if minutes == 0:
        return "不提前"
    if minutes == 1440:
        return "提前 1 天"
    if minutes % 60 == 0:
        return f"提前 {minutes // 60} 小时"
    return f"提前 {minutes} 分钟"


class ReminderSettings(Panel):
    def __init__(self, parent, options, *, action="保存设置"):
        super().__init__(parent, "提醒设置", "sliders-horizontal")
        self.setMinimumWidth(440)
        self.options = options
        self.enabled = self.setting(
            "待办提醒", "应用运行时生效，每项逾期只提醒一次", options.enabled
        )
        minutes = sorted({0, 15, 30, 60, 120, 1440, options.lead_minutes})
        self.lead = choices({n: lead_label(n) for n in minutes}, options.lead_minutes)
        self.hour = choices({h: f"{h:02d}:00" for h in range(24)}, options.daily_hour)
        form = FieldForm()
        for title, control in (("定时待办", self.lead), ("全天待办", self.hour)):
            control.setAccessibleName(title)
            form.add_field(title, control)
        self.body.addLayout(form)
        self.desktop = self.setting("系统通知", "同时在系统通知中心提醒", options.desktop_alerts)
        for control in (self.lead, self.hour, self.desktop):
            control.setEnabled(options.enabled)
            self.enabled.toggled.connect(control.setEnabled)
        self.buttons(action)

    def values(self):
        return replace(
            self.options,
            enabled=self.enabled.isChecked(),
            lead_minutes=self.lead.currentData(),
            daily_hour=self.hour.currentData(),
            desktop_alerts=self.desktop.isChecked(),
        )


class ReminderPanel(Panel):
    def __init__(self, parent, service, board):
        super().__init__(parent, "待办提醒", "bell")
        self.service = service
        self.board = board
        self.resize(724, 432)
        self.setMinimumWidth(602)
        self.items = ()
        self.settings = button(self.top, "提醒设置", self.configure)
        self.settings.setIcon(icon("sliders-horizontal"))
        overview = QHBoxLayout()
        self.summary = label("", 13, MUTED)
        self.summary.setWordWrap(True)
        overview.addWidget(self.summary, 1)
        self.selection_hint = label("", 12, MUTED)
        overview.addWidget(self.selection_hint)
        self.body.addLayout(overview)
        self.table = RecordTable(
            ["待办提醒"],
            stretch=0,
            symbol="check-circle",
            empty="暂无需要处理的待办",
        )
        self.table.setAccessibleName("待处理的提醒")
        self.table.setMinimumHeight(150)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        install_rows(self.table)
        self.body.addWidget(self.table, 1)
        self.feedback = label("", 13, ACCENT)
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.body.addWidget(self.feedback)
        row = QHBoxLayout()
        self.remove = button(row, "删除", self.delete_tasks)
        self.remove.setObjectName("forget")
        row.addStretch()
        self.keep = button(row, "保留，不再提醒", self.keep_task)
        self.keep.setToolTip("保留待办，改期前不再提醒")
        self.later = button(row, "10 分钟后提醒", self.snooze)
        self.reschedule = button(row, "改期", self.change_due)
        button(row, "关闭", self.accept)
        self.complete = button(row, "标为完成", self.complete_task)
        self.complete.setObjectName("primary")
        self.body.addLayout(row)
        self.table.itemSelectionChanged.connect(self.update_actions)
        self.reload()

    def reload(self):
        self.alerts_enabled = False
        try:
            self.items = self.service.list_pending()
            self.alerts_enabled = self.service.options().enabled
            overdue = sum(r.kind == "overdue" for r in self.items)
            parts = []
            if not self.alerts_enabled:
                parts.append("自动提醒已关闭")
            if self.items:
                parts.append(f"{len(self.items)} 项待处理")
            if overdue:
                parts.append(f"{overdue} 项逾期")
            self.summary.setText("  ·  ".join(parts))
            self.summary.setVisible(bool(parts))
        except StorageError:
            self.items = ()
            self.summary.setText("暂时无法读取待办提醒，请稍后重试。")
            self.summary.show()
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(self.items))
            status = {"today": "今天到期", "soon": "即将到期", "overdue": "已逾期"}
            for i, reminder in enumerate(self.items):
                task = reminder.task
                row = Row(
                    task.data.title,
                    f"{due_label(task.data.due)}  ·  {task.topic or '主聊天'}",
                    status[reminder.kind],
                    "clock",
                    "danger" if reminder.kind == "overdue" else "accent",
                )
                cell = QTableWidgetItem(row.title)
                cell.setData(Qt.ItemDataRole.UserRole, row)
                description = f"{row.title}，{row.subtitle}，{row.trailing}"
                cell.setData(Qt.ItemDataRole.AccessibleTextRole, description)
                cell.setToolTip(tip_text(description))
                self.table.setItem(i, 0, cell)
        self.update_actions()

    def selected(self):
        rows = sorted(i.row() for i in self.table.selectionModel().selectedRows())
        return tuple(self.items[i] for i in rows)

    def update_actions(self):
        chosen = self.selected()
        single = len(chosen) == 1
        self.selection_hint.setText(
            f"已选 {len(chosen)} 项" if len(chosen) > 1
            else "按住 Shift 可多选" if len(self.items) > 1 and single
            else "选中待办后可处理" if not chosen else ""
        )
        self.selection_hint.setVisible(bool(self.items and self.selection_hint.text()))
        for control in (self.complete, self.reschedule, self.keep):
            control.setVisible(single)
            control.setEnabled(single)
        self.later.setVisible(self.alerts_enabled and single and chosen[0].kind != "overdue")
        self.remove.setVisible(bool(chosen))
        self.remove.setEnabled(bool(chosen))
        self.remove.setText(f"删除 {len(chosen)} 项" if len(chosen) > 1 else "删除")

    def apply(self, change, message):
        app = getattr(self.parent(), "service", None)
        if getattr(app, "reminders", self.service) is not self.service or getattr(
            getattr(app, "auth", None), "changing", False
        ):
            self.reject()
            return
        color = ACCENT
        try:
            change()
        except (ValueError, StorageError) as exc:
            color = DANGER
            message = str(exc) if isinstance(exc, TaskConflict) else "未能保存，请核对后重试。"
        self.reload()
        tint(self.feedback, color)
        self.feedback.setText(message)
        self.feedback.show()

    def configure(self):
        try:
            options = self.service.options()
        except StorageError:
            self.summary.setText("暂时无法读取提醒设置，请稍后重试。")
            self.summary.show()
            return
        dlg = ReminderSettings(self, options)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            new = dlg.values()
            self.apply(lambda: self.service.configure(new), "已保存提醒设置。")
        dlg.deleteLater()

    def complete_task(self):
        task = self.selected()[0].task
        self.apply(lambda: self.board.complete(task.id, task.version), "已标为完成。")

    def change_due(self):
        task = self.selected()[0].task
        dlg = DueEditor(self, task.data.due)
        title = label(task.data.title, 13, MUTED)
        title.setWordWrap(True)
        dlg.body.insertWidget(1, title)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            data = task.data.model_copy(update={"due": dlg.value})
            self.apply(lambda: self.board.save(data, previous=task), "已更新截止时间。")
        dlg.deleteLater()

    def keep_task(self):
        reminder = self.selected()[0]
        self.apply(lambda: self.service.keep(reminder), "待办已保留，改期前不再提醒。")

    def snooze(self):
        reminder = self.selected()[0]
        until = datetime.now() + timedelta(minutes=10)
        self.apply(lambda: self.service.snooze(reminder, until), "将在 10 分钟后提醒。")

    def delete_tasks(self):
        tasks = tuple(item.task for item in self.selected())
        dlg = Panel(self, f"删除 {len(tasks)} 项待办？", "trash")
        preview = PlainEdit(
            "\n\n".join(
                f"「{t.topic or '主聊天'}」{t.data.title}  ·  {due_label(t.data.due)}"
                for t in tasks
            )
        )
        preview.setObjectName("record")
        preview.setReadOnly(True)
        preview.setFixedHeight(min(260, len(tasks) * 48 + 40))
        dlg.body.addWidget(preview)
        dlg.info("删除后移至「待办 → 已取消」，可从那里恢复。")
        dlg.buttons("确认删除", danger=True)
        if dlg.exec() == QDialog.DialogCode.Accepted:
            self.apply(
                lambda: self.board.cancel_tasks(tasks), f"已将 {len(tasks)} 项移至「已取消」。"
            )
        dlg.deleteLater()
