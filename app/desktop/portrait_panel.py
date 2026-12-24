"""关于我。页面默认只加载结论与来源编号，点开某条依据才在本机读取原话。"""

from datetime import UTC

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QTableWidgetItem,
)
from sqlalchemy.exc import SQLAlchemyError

from app.db.history import History
from app.db.portrait import BASIS, CATEGORIES, SCENES, STYLES, display
from app.desktop.dialogs import Panel, RecordTable
from app.desktop.widgets import ACCENT, label


def button(row, title, callback):
    item = QPushButton(title)
    item.setAutoDefault(False)
    item.clicked.connect(callback)
    row.addWidget(item)
    return item


def choices(items, value=None):
    box = QComboBox()
    for key, text in items.items():
        box.addItem(text, key)
    if value is not None:
        box.setCurrentIndex(box.findData(value))
    return box


class PortraitEditor(Panel):
    def __init__(self, parent, entry=None):
        super().__init__(parent, "确认或更正" if entry else "添加到画像", "pencil-simple")
        self.entry = entry
        self.store = parent.store
        self.saved = None
        self.category = choices(CATEGORIES, entry.category if entry else None)
        self.category.setDisabled(entry is not None)
        self.scene = choices(SCENES, entry.scene if entry else None)
        self.scope = choices(parent.scopes, entry.scope if entry else None)
        self.style_choice = choices(
            {k: v[1] for k, v in STYLES.items()},
            entry.value if entry and entry.category == "preference" else None,
        )
        self.value = QLineEdit()
        self.value.setPlaceholderText("用一句话描述，最多 120 字")
        self.value.setMaxLength(120)
        if entry and entry.category != "preference":
            self.value.setText(entry.value)
        form = QFormLayout()
        form.setSpacing(12)
        for title, widget in (
            ("维度", self.category),
            ("场景", self.scene),
            ("适用范围", self.scope),
            ("协作方式", self.style_choice),
            ("内容", self.value),
        ):
            form.addRow(title, widget)
        self.fields = form
        self.body.addLayout(form)
        self.local = QCheckBox("仅在本机查看")
        self.local.setChecked(entry.local_only if entry else True)
        self.body.addWidget(self.local)
        self.info("取消勾选后，相关场景会自动使用协作方式。其他内容发送给模型前仍需逐次确认。")
        self.info("确认后自动推断不能覆盖此项。更正后不再发送旧问答与摘要。")
        self.category.currentIndexChanged.connect(self.update_fields)
        self.update_fields()
        self.buttons("确认保存")

    def update_fields(self):
        style = self.category.currentData() == "preference"
        for field, visible in ((self.style_choice, style), (self.value, not style)):
            field.setVisible(visible)
            self.fields.labelForField(field).setVisible(visible)

    def accept(self):
        category = self.category.currentData()
        value = self.style_choice.currentData() if category == "preference" else self.value.text()
        try:
            self.saved = self.store.edit(
                scene=self.scene.currentData(),
                category=category,
                value=value,
                scope=self.scope.currentData(),
                local_only=self.local.isChecked(),
                previous=self.entry,
            )
        except ValueError as exc:
            QMessageBox.warning(self, "请核对", str(exc))
            return
        except SQLAlchemyError:
            QMessageBox.warning(self, "保存失败", "请重新打开画像后再试。")
            return
        super().accept()


class PortraitPanel(Panel):
    def __init__(self, parent, store):
        super().__init__(parent, "关于我", "brain")
        self.store = store
        self.resize(760, 550)
        self.setMinimumWidth(670)
        self.scopes = {
            0: "所有会话",
            **{t.id: t.name for t in History(store.sessions, owner_id=store.owner).topics()},
        }
        self.info("身份资料与学习时长由「个人记忆」单独管理。这里按场景整理协作偏好和个人自述。")
        row = QHBoxLayout()
        self.filter = choices({"all": "全部维度", **CATEGORIES})
        self.filter.currentIndexChanged.connect(self.reload)
        row.addWidget(self.filter)
        self.learning = button(row, "学习设置", self.settings)
        row.addStretch()
        button(row, "＋ 添加", lambda: self.edit(None)).setObjectName("primary")
        self.body.addLayout(row)
        self.table = RecordTable(
            ["维度", "内容", "适用场景", "依据", "使用方式"],
            stretch=1,
            symbol="user-circle",
            empty="当前范围还没有画像记录",
        )
        self.table.currentCellChanged.connect(self.selected)
        self.body.addWidget(self.table, 1)
        self.details = label("", 13, ACCENT)
        self.details.setWordWrap(True)
        self.body.addWidget(self.details)
        evidence = QHBoxLayout()
        self.sources = QComboBox()
        evidence.addWidget(self.sources, 1)
        self.original = button(evidence, "查看原话", self.show_source)
        self.sources.currentIndexChanged.connect(self.check_source)
        self.body.addLayout(evidence)
        self.info("待核实的偏好不会套用。当前要求优先，临时对话不使用画像。")
        actions = QHBoxLayout()
        self.forget = button(actions, "忘记此项", self.remove)
        self.forget.setObjectName("forget")
        actions.addStretch()
        self.modify = button(actions, "确认或更正", lambda: self.edit(self.entry))
        button(actions, "完成", self.accept).setObjectName("primary")
        self.body.addLayout(actions)
        self.reload()

    def reload(self, _index=None, *, focus=None):
        disabled = self.store.disabled()
        self.learning.setText("学习设置" + (f" · 已停用 {len(disabled)} 类" if disabled else ""))
        category = self.filter.currentData()
        self.items = [r for r in self.store.entries() if category in ("all", r.category)]
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.items))
        current = 0
        for i, r in enumerate(self.items):
            if r.id == focus:
                current = i
            mode = (
                "已停用"
                if r.category in disabled
                else "仅本机"
                if r.local_only
                else "暂不使用"
                if r.basis == "pending"
                else "核心记忆"
                if r.version == r.core_version
                else "自动适配"
                if r.category == "preference"
                else "逐次确认"
            )
            for col, text in enumerate(
                (CATEGORIES[r.category], display(r), SCENES[r.scene], BASIS[r.basis], mode)
            ):
                item = QTableWidgetItem(text)
                item.setToolTip(text)
                self.table.setItem(i, col, item)
        self.table.selectRow(current)
        self.table.blockSignals(False)
        self.selected(current if self.items else -1)

    def selected(self, row, *_):
        self.entry = self.items[row] if row >= 0 else None
        self.sources.clear()
        self.modify.setEnabled(bool(self.entry))
        self.forget.setEnabled(bool(self.entry))
        self.original.setEnabled(False)
        for item in (self.sources, self.original, self.modify, self.forget):
            item.setVisible(bool(self.entry))
        if not self.entry:
            self.details.setText("可以手动添加，也可以在普通对话中表达长期协作偏好。")
            return
        try:
            sources = self.store.sources(self.entry)
        except (ValueError, SQLAlchemyError):
            self.details.setText("记录已变化，请重新打开。")
            return
        self.details.setText(
            f"{self.scopes.get(self.entry.scope, '原专题')}  ·  版本 {self.entry.version}  ·  {len(sources)} 条依据  ·  {display(self.entry)}"
        )
        for e, chat in sources:
            stamp = e.created_at.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
            origin = (
                f"桌面对话 · 问答 #{e.turn_id}"
                if chat
                else "本机设置"
                if e.origin == "manual"
                else "命令行 · 未保存原话"
            )
            self.sources.addItem(f"{stamp}    {origin}", e.interaction_id if chat else None)
        self.check_source()

    def check_source(self):
        self.original.setEnabled(bool(self.sources.currentData()))

    def show_source(self):
        try:
            text = self.store.original(self.entry, self.sources.currentData())
        except (ValueError, SQLAlchemyError):
            text = None
        if not text:
            QMessageBox.warning(self, "来源不可用", "请重新打开画像后核对。")
            return
        dialog = Panel(self, "我的原话", "chat-text")
        dialog.info("仅在本机查看这条用户消息。")
        view = QPlainTextEdit(text)
        view.setReadOnly(True)
        view.setObjectName("record")
        dialog.body.addWidget(view)
        dialog.buttons()
        dialog.exec()
        dialog.deleteLater()

    def edit(self, entry):
        dialog = PortraitEditor(self, entry)
        if dialog.exec():
            self.filter.setCurrentIndex(0)
            self.reload(focus=dialog.saved)
        dialog.deleteLater()

    def remove(self):
        answer = QMessageBox.question(
            self,
            "忘记画像",
            "删除这项结论和依据关联？历史原文仍可查看，旧问答和摘要不会再发送。新消息可以形成新依据。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            try:
                self.store.forget(self.entry)
                self.reload()
            except (ValueError, SQLAlchemyError):
                QMessageBox.warning(self, "未完成", "请重新打开画像后核对。")

    def settings(self):
        dialog = Panel(self, "学习设置", "sliders-horizontal")
        dialog.info("取消勾选会停用这类画像的学习与使用。已有记录保留在本机，设置重启后仍生效。")
        disabled = self.store.disabled()
        boxes = {}
        for key, title in CATEGORIES.items():
            box = QCheckBox(title)
            box.setChecked(key not in disabled)
            boxes[key] = box
            dialog.body.addWidget(box)
        dialog.buttons("保存设置")
        if dialog.exec():
            for key, box in boxes.items():
                if (key in disabled) == box.isChecked():
                    self.store.set_learning(key, box.isChecked())
            self.reload()
        dialog.deleteLater()
