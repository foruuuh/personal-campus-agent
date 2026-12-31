"""关于我。页面默认只加载结论与来源编号，点开某条依据才在本机读取原话。"""

from datetime import UTC

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QTableWidgetItem,
)

from app.desktop.dialogs import Panel, RecordTable, button, choices
from app.desktop.menus import LineEdit, PlainEdit
from app.desktop.theme import MUTED, icon, label, tip_text
from app.services.contracts import BASIS, CATEGORIES, SCENES, STYLES, StorageError, display


class PortraitEditor(Panel):
    def __init__(self, parent, entry=None):
        super().__init__(parent, "确认或更正" if entry else "添加到画像", "pencil-simple")
        self.setMinimumWidth(456)
        self.entry = entry
        self.store = parent.store
        self.saved = None
        self.category = choices(CATEGORIES, entry.category if entry else None)
        self.category.setDisabled(entry is not None)
        self.scene = choices(SCENES, entry.scene if entry else None)
        self.scope = choices(parent.scopes, entry.scope if entry else None)
        self.scope.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.style_choice = choices(
            {k: v[1] for k, v in STYLES.items()},
            entry.value if entry and entry.category == "preference" else None,
        )
        self.value = LineEdit()
        self.value.setPlaceholderText("用一句话描述，最多 500 字")
        self.value.setMaxLength(500)
        if entry and entry.category != "preference":
            self.value.setText(entry.value)
        form = QFormLayout()
        form.setSpacing(10)
        form.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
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
        self.local = self.setting(
            "仅在本机查看",
            "关闭时，助手可在相关对话中自动使用这条画像。",
            entry.local_only if entry else False,
        )
        self.info("确认后，自动推断无法覆盖此项。更正后不再自动发送相关旧问答。")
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
        except StorageError:
            QMessageBox.warning(self, "保存失败", "请重新打开画像后再试。")
            return
        super().accept()


class PortraitPanel(Panel):
    def __init__(self, parent, store):
        super().__init__(parent, "关于我", "user-circle")
        self.store = store
        self.resize(760, 550)
        self.setMinimumWidth(590)
        self.scopes = {
            0: "所有会话",
            **{t.id: t.name for t in store.topics()},
        }
        self.learning = button(self.top, "学习设置", self.settings)
        self.learning.setIcon(icon("sliders-horizontal"))
        create = button(self.top, "添加画像", lambda: self.edit(None))
        create.setObjectName("primary")
        create.setIcon(icon("plus", "inverse"))
        row = QHBoxLayout()
        self.filter = choices({"all": "全部维度", **CATEGORIES})
        self.filter.setAccessibleName("画像维度")
        self.filter.setObjectName("organizerFilter")
        self.filter.currentIndexChanged.connect(self.reload)
        row.addWidget(self.filter)
        row.addStretch()
        self.count = label("", 13, MUTED)
        row.addWidget(self.count)
        self.body.addLayout(row)
        self.table = RecordTable(
            ["维度", "内容", "适用场景", "依据", "使用方式"],
            stretch=1,
            symbol="user-circle",
            empty="当前范围还没有画像记录",
        )
        self.table.setAccessibleName("个人画像")
        # 长目标允许换行，窄窗按像素滚动，单行记录沿用公共表格行高。
        rows = self.table.verticalHeader()
        rows.setMinimumSectionSize(rows.defaultSectionSize())
        rows.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.currentCellChanged.connect(self.selected)
        self.body.addWidget(self.table, 1)
        self.details = label("", 13, MUTED)
        self.details.setWordWrap(True)
        self.body.addWidget(self.details)
        evidence = QHBoxLayout()
        self.heading = label("来源记录", 13, bold=True)
        evidence.addWidget(self.heading)
        self.sources = QComboBox()
        self.sources.setAccessibleName("画像来源")
        self.sources.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.sources.setObjectName("organizerSource")
        evidence.addWidget(self.sources, 1)
        self.original = button(evidence, "查看原话", self.show_source)
        self.sources.currentIndexChanged.connect(self.check_source)
        self.body.addLayout(evidence)
        self.note = label("当前要求优先，待核实的偏好不会套用。临时对话不使用画像。", 12, MUTED)
        self.note.setWordWrap(True)
        self.body.addWidget(self.note)
        actions = QHBoxLayout()
        self.forget = button(actions, "忘记此项", self.remove)
        self.forget.setObjectName("forget")
        actions.addStretch()
        self.modify = button(actions, "确认或更正", lambda: self.edit(self.entry))
        button(actions, "完成", self.accept)
        self.body.addLayout(actions)
        self.reload()

    def reload(self, _index=None, *, focus=None):
        disabled = self.store.disabled()
        self.learning.setText("学习设置" + (f" · 已停用 {len(disabled)} 类" if disabled else ""))
        category = self.filter.currentData()
        self.items = [r for r in self.store.entries() if category in ("all", r.category)]
        pending = sum(r.basis == "pending" for r in self.items)
        summary = f"{len(self.items)} 条画像"
        self.count.setText(f"{summary}  ·  {pending} 条待核实" if pending else summary)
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
                else "按需使用"
            )
            for col, text in enumerate(
                (CATEGORIES[r.category], display(r), SCENES[r.scene], BASIS[r.basis], mode)
            ):
                item = QTableWidgetItem(text)
                item.setToolTip(tip_text(text))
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
        for item in (
            self.heading,
            self.sources,
            self.original,
            self.modify,
            self.forget,
            self.note,
        ):
            item.setVisible(bool(self.entry))
        if not self.entry:
            self.details.setText("可手动添加画像，或在普通对话中告诉助手你的目标和偏好。")
            return
        try:
            sources = self.store.sources(self.entry)
        except (ValueError, StorageError):
            self.details.setText("记录已变化，请重新打开。")
            return
        scope = self.scopes.get(self.entry.scope, "原专题")
        self.details.setText(f"{scope}  ·  版本 {self.entry.version}  ·  {len(sources)} 条依据")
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
        except (ValueError, StorageError):
            text = None
        if not text:
            QMessageBox.warning(self, "来源不可用", "请重新打开画像后核对。")
            return
        dialog = Panel(self, "我的原话", "chat-text")
        dialog.info("仅在本机查看这条用户消息。")
        view = PlainEdit(text)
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
            "删除这项结论和依据关联？原文保留，相关旧问答不再自动发送。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer == QMessageBox.StandardButton.Yes:
            try:
                self.store.forget(self.entry)
                self.reload()
            except (ValueError, StorageError):
                QMessageBox.warning(self, "未完成", "请重新打开画像后核对。")

    def settings(self):
        dialog = Panel(self, "学习设置", "sliders-horizontal")
        dialog.info("取消勾选后，助手将停止学习和使用该类画像。已有记录保留在本机。")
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
