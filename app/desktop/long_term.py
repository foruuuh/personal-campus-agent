"""本机管理核心授权和整理队列。定时器不直接在 UI 线程访问历史。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from time import monotonic

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QHBoxLayout, QMessageBox, QSpinBox, QTableWidgetItem
from sqlalchemy.exc import SQLAlchemyError

from app.db.portrait import CATEGORIES, SCENES
from app.desktop.dialogs import Panel, RecordTable
from app.desktop.widgets import label
from app.memory.consolidation import consolidate
from app.memory.store import MemoryStore, Options, CORE_LIMIT
from app.memory.tools import LABELS


class Organizer:
    def __init__(self, parent, sessions):
        self.store = MemoryStore(sessions, 1)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory")
        self.task = None
        self.last = 0
        self.timer = QTimer(parent)
        self.timer.timeout.connect(self.tick)
        self.timer.start(5000)
        self.window = parent

    def tick(self):
        if self.window.worker or not self.window.extract or self.window.closing:
            return
        if self.task and not self.task.done():
            return
        self.task = self.pool.submit(self.run)

    def run(self):
        try:
            config = self.store.options()
            if config.background and monotonic() - self.last >= config.interval:
                consolidate(self.store.sessions, self.store.owner)
                self.last = monotonic()
        except (SQLAlchemyError, ValueError):
            logging.getLogger("campus.trace").warning("[Memory] 后台整理暂缓，下次自动重试。")

    def close(self):
        self.timer.stop()
        self.pool.shutdown(wait=True, cancel_futures=True)


class LongTermPanel(Panel):
    def __init__(self, parent, memory):
        super().__init__(parent, "核心与整理", "brain")
        self.resize(610, 610)
        self.store = memory.long_term
        self.epoch = memory.context_epoch()
        settings = self.store.options()
        self.info(
            "勾选后，普通对话可自动向模型发送这些资料，无需逐次询问。协作偏好按场景使用。更改内容后需重新勾选。"
        )
        self.items = [i for i in self.store.list() if i.pinnable]
        self.table = RecordTable(
            ["核心", "内容", "类别", "场景"],
            stretch=1,
            symbol="brain",
            empty="暂无可选资料，请先在个人记忆或关于我中添加",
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
                cell.setToolTip(text)
                self.table.setItem(row, col, cell)
        self.body.addWidget(self.table, 1)
        self.count = label("", 13)
        self.body.addWidget(self.count)
        self.table.itemChanged.connect(self.refresh)
        self.refresh()
        self.auto_notes = self.setting(
            "自动积累兴趣和技能",
            "仅处理本人明确表达的低敏、稳定信息。共享前仍需确认，已选核心除外。",
            settings.auto_notes,
        )
        self.background = self.setting(
            "在本机后台整理",
            "归档后合并重复的协作偏好。不额外调用模型。关闭时清空未处理的观察。",
            settings.background,
        )
        line = QHBoxLayout()
        self.interval = QSpinBox()
        self.interval.setRange(5, 3600)
        self.interval.setValue(settings.interval)
        self.interval.setSuffix(" 秒")
        self.batch = QSpinBox()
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
        self.count.setText(
            f"已选 {len(self.selected())} / {CORE_LIMIT}　·　仅本机、单日、专题与推断内容不可选"
        )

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
        except SQLAlchemyError:
            QMessageBox.warning(self, "无法保存", "本机数据库暂不可用，请稍后重试。")
            return
        super().accept()
