"""本机管理核心授权和整理队列。定时器不直接在 UI 线程访问历史。"""

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QSpinBox, QTableWidgetItem

from app.desktop.cards import ReceiptCard
from app.desktop.dialogs import Panel, RecordTable
from app.desktop.menus import use_step_menu
from app.desktop.theme import tip_text
from app.desktop.widgets import ChatPage, ReplyRow, label
from app.services.contracts import CATEGORIES, CORE_LIMIT, LABELS, SCENES, Options, StorageError


class Organizer:
    def __init__(self, parent, learning):
        self.learning = learning
        self.timer = QTimer(parent)
        self.timer.timeout.connect(self.tick)
        self.timer.start(5000)
        self.window = parent

    def deliver(self):
        # 只更新提交学习任务的那条回复。迟到的结果不追加到新消息，也不改写聊天原文。
        if self.window.closing or self.window.worker:
            return
        page = self.window.page
        if (
            not isinstance(page, ChatPage)
            or not page.chat_id
            or page.session.background is not self.learning
        ):
            return
        for receipt in self.learning.take_receipts(page.chat_id):
            row = page.findChild(ReplyRow, f"answer-{receipt.operation_id}")
            if row is not None:
                links = {(receipt.tool, receipt.operation_id): ("个人记忆", "show_memory")}
                card = ReceiptCard((receipt,), links)
                row.content.insertWidget(
                    row.content.indexOf(row.followups) if row.followups else -1, card
                )

    def tick(self):
        self.deliver()
        count = self.learning.pending_count
        self.window.memory_badge.setText(f"待审 {count}" if count else "")
        self.window.memory_badge.setVisible(bool(count))
        if (
            self.window.worker
            or not self.window.extract
            or self.window.closing
            or self.window.local
        ):
            return
        self.learning.tick()

    def close(self):
        self.timer.stop()


class LongTermPanel(Panel):
    def __init__(self, parent, memory):
        super().__init__(parent, "记忆设置", "brain")
        self.resize(610, 610)
        self.store = memory.long_term
        self.epoch = memory.context_epoch()
        settings = self.store.options()
        self.count = label("", 12, role="counter")
        self.top.addWidget(self.count)
        self.info("普通对话优先使用勾选的记忆。修改内容后需重新勾选。")
        self.items = [i for i in self.store.list() if i.pinnable]
        self.table = RecordTable(
            ["核心", "内容", "类别", "场景"],
            stretch=1,
            symbol="brain",
            empty="暂无可选记忆，可在「关于我」添加",
        )
        self.table.setAccessibleName("核心记忆")
        self.table.setMinimumHeight(145)
        self.table.setRowCount(len(self.items))
        for row, item in enumerate(self.items):
            pick = QTableWidgetItem()
            pick.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
            pick.setCheckState(
                Qt.CheckState.Checked if item.access == "core" else Qt.CheckState.Unchecked
            )
            self.table.setItem(row, 0, pick)
            category = LABELS[item.slot] if item.kind == "claim" else CATEGORIES[item.category]
            scene = SCENES[item.scene] if item.category == "preference" else "通用"
            for col, text in enumerate((item.value, category, scene), 1):
                cell = QTableWidgetItem(text)
                cell.setToolTip(tip_text(text))
                self.table.setItem(row, col, cell)
        self.body.addWidget(self.table, 1)
        self.count.setToolTip("仅本机、单日、专题和推断内容不可选。协作偏好按场景使用。")
        self.table.itemChanged.connect(self.refresh)
        self.refresh()
        self.auto_notes = self.setting(
            "自动保存记忆",
            "仅保存明确、低风险的信息。关闭后，新建议需先审核。",
            settings.auto_notes,
        )
        self.background = self.setting(
            "后台整理偏好",
            "本机合并重复偏好。关闭会清空尚未处理的记录。",
            settings.background,
        )
        line = QHBoxLayout()
        self.interval = QSpinBox()
        self.interval.setRange(5, 3600)
        self.interval.setValue(settings.interval)
        self.interval.setSuffix(" 秒")
        self.batch = QSpinBox()
        use_step_menu(self.interval)
        use_step_menu(self.batch)
        self.batch.setRange(1, 100)
        self.batch.setValue(settings.batch_size)
        self.batch.setSuffix(" 条")
        for title, control in (("整理间隔", self.interval), ("每批最多", self.batch)):
            control.setAccessibleName(title)
            control.setEnabled(settings.background)
            self.background.toggled.connect(control.setEnabled)
            line.addWidget(label(title, 13))
            line.addWidget(control)
        self.body.addLayout(line)
        self.buttons("保存设置")

    def selected(self):
        return [
            i
            for row, i in enumerate(self.items)
            if self.table.item(row, 0).checkState() == Qt.CheckState.Checked
        ]

    def refresh(self):
        self.count.setText(f"核心记忆  {len(self.selected())} / {CORE_LIMIT}")

    def accept(self):
        try:
            self.store.configure(
                self.selected(),
                Options(
                    self.background.isChecked(),
                    self.interval.value(),
                    self.batch.value(),
                    self.auto_notes.isChecked(),
                ),
                expected_epoch=self.epoch,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "无法保存", str(exc))
            return
        except StorageError:
            QMessageBox.warning(self, "无法保存", "本机数据库暂不可用，请稍后重试。")
            return
        super().accept()
