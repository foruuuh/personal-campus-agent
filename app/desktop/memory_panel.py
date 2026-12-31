"""仅本机的记忆管理。选中记忆只查元数据，点开原话才读取对应的用户消息。"""

from datetime import UTC, time

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QTableWidgetItem,
)

from app.desktop.dialogs import Panel, RecordTable, button
from app.desktop.long_term import LongTermPanel
from app.desktop.menus import LineEdit, PlainEdit
from app.desktop.portrait_panel import PortraitPanel
from app.desktop.records_panel import RecordsPanel
from app.desktop.rows import Row, install_rows
from app.desktop.theme import ACCENT, MUTED, icon, label, tip_text
from app.services.contracts import EDUCATION_LABELS, LABELS, SharePolicy, StaleClaim, StorageError

ORIGINS = {
    "chat": "聊天中本人确认",
    "manual": "本机手动设置",
    "correction": "在记忆页更正",
    "legacy": "旧版导入，原始来源未知",
}
HINTS = {
    "study_end": "使用 24 小时制，例如 21:30",
    "focus_minutes": "填写 1 到 240 之间的整数，单位为分钟",
    "break_minutes": "填写 0 到 240 之间的整数，单位为分钟",
    "grade": "填写正整数",
}


def format_value(claim):
    if isinstance(claim.value, time):
        return claim.value.strftime("%H:%M")
    if claim.field == "education_level":
        return EDUCATION_LABELS[claim.value]
    return str(claim.value)


def scope_name(claim):
    if claim.only_on:
        return str(claim.only_on)
    return "个人资料" if claim.kind == "profile" else "长期偏好"


def ordered_claims(claims):
    return sorted(
        claims,
        key=lambda c: (
            c.only_on is not None,
            -c.only_on.toordinal() if c.only_on else 0,
            list(LABELS).index(c.field),
        ),
    )


def claim_summary(claim):
    value = format_value(claim)
    caption = scope_name(claim)
    if claim.field == "grade":
        value += " 年级"
    elif claim.field in ("focus_minutes", "break_minutes"):
        period = "专注" if claim.field == "focus_minutes" else "休息"
        value = f"{period} {value} 分钟"
    else:
        caption = f"{LABELS[claim.field]}  ·  {caption}"
    return value, caption


def claim_item(claim, permission):
    value, caption = claim_summary(claim)
    row = Row(
        value,
        caption,
        permission,
        tone="accent" if claim.policy == SharePolicy.LOCAL else "muted",
    )
    item = QTableWidgetItem(value)
    item.setData(Qt.ItemDataRole.UserRole, row)
    description = f"{caption}，{value}，{permission}"
    item.setData(Qt.ItemDataRole.AccessibleTextRole, description)
    item.setToolTip(tip_text(description))
    return item


class Correction(Panel):
    def __init__(self, parent, claim):
        super().__init__(parent, "更正" + LABELS[claim.field], "pencil-simple")
        self.claim = claim
        self.info(f"仅更改「{scope_name(claim)}」这一项，共享权限不变。")
        if claim.field == "education_level":
            self.editor = QComboBox()
            for level, text in EDUCATION_LABELS.items():
                self.editor.addItem(text, level.value)
            self.editor.setCurrentText(format_value(claim))
        else:
            self.info(HINTS.get(claim.field, "最多 120 个字符。若要删除，请使用「忘记此项」。"))
            self.editor = LineEdit(format_value(claim))
            self.editor.selectAll()
        self.body.addWidget(self.editor)
        self.info("更正后保留本机历史，相关旧问答不再自动发给模型。")
        self.buttons("保存更正")
        self.editor.setFocus()

    def accept(self):
        try:
            if isinstance(self.editor, QComboBox):
                value = self.editor.currentData()
            else:
                value = self.editor.text().strip()
                if self.claim.field in ("focus_minutes", "break_minutes", "grade"):
                    value = int(value)
            self.parent().memory.correct(self.claim, value)
        except StaleClaim:
            QMessageBox.warning(self, "内容已变化", "请重新选择要更正的记忆。")
            self.reject()
            return
        except ValueError:
            QMessageBox.warning(self, "请检查输入", HINTS.get(self.claim.field, "请填写有效内容。"))
            return
        except StorageError:
            QMessageBox.warning(self, "更正失败", "未能保存更正，请稍后再试。")
            return
        super().accept()


class MemoryPanel(Panel):
    def __init__(self, parent, memory):
        super().__init__(parent, "个人记忆", "brain")
        self.memory = memory
        self.resize(748, 594)
        self.setMinimumWidth(580)
        if memory.portrait:
            self.settings = button(self.top, "记忆设置", self.show_long_term)
            self.settings.setToolTip("管理核心记忆、自动记录和后台整理")
            self.settings.setIcon(icon("sliders-horizontal"))
            self.about = button(self.top, "关于我", self.show_portrait)
            self.about.setObjectName("portraitLink")
            self.about.setIcon(icon("user-circle", ACCENT))
            self.about.setToolTip("查看和管理个人画像")
        navigation = QHBoxLayout()
        navigation.addWidget(label("资料与学习偏好", role="itemTitle"))
        self.count = label("", 12, MUTED)
        navigation.addWidget(self.count)
        navigation.addStretch()
        if memory.background:
            self.review = button(navigation, "资料建议", self.review_suggestions)
            self.review.setObjectName("organizerLink")
        self.records_button = None
        if not memory.temporary and memory.records is not None:
            self.records_button = button(navigation, "经历与事实", self.show_records)
            self.records_button.setObjectName("organizerLink")
            self.records_button.setToolTip("查看经历、事实与待审核记录")
        self.body.addLayout(navigation)
        self.table = RecordTable(
            ["资料与学习偏好"],
            stretch=0,
            symbol="brain",
            empty="还没有保存的资料或学习偏好",
        )
        install_rows(self.table)
        self.table.setAccessibleName("资料与学习偏好")
        self.body.addWidget(self.table, 1)
        self.heading = label("来源记录", role="fieldLabel")
        self.source_text = label("", 13, MUTED)
        self.source_text.setWordWrap(True)
        self.sources = QComboBox()
        self.sources.setObjectName("organizerSource")
        self.sources.setAccessibleName("来源记录")
        self.sources.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        line = QHBoxLayout()
        line.addWidget(self.heading)
        line.addWidget(self.source_text, 1)
        line.addWidget(self.sources, 1)
        self.body.addLayout(line)
        self.original = button(line, "查看原话", self.open_original)
        self.note = label("", 12, MUTED)
        self.note.setWordWrap(True)
        self.body.addWidget(self.note)
        controls = QHBoxLayout()
        self.forget = button(controls, "忘记此项", self.forget_current)
        self.forget.setObjectName("forget")
        controls.addStretch()
        self.policy = button(controls, "", self.toggle_policy)
        self.edit = button(controls, "更正", self.edit_current)
        button(controls, "完成", self.accept).setObjectName("primary")
        self.body.addLayout(controls)
        self.table.currentCellChanged.connect(self.select_row)
        self.sources.currentIndexChanged.connect(self.select_source)
        self.reload()

    def review_suggestions(self):
        queue = self.memory.background
        dialog = Panel(self, "记忆建议", "brain")
        dialog.resize(580, 420)
        dialog.info("未处理的建议会留到下次审核。")
        table = RecordTable(
            ["选择", "建议保存的内容"], stretch=1, symbol="brain", empty="暂无待审核建议"
        )
        dialog.body.addWidget(table, 1)
        controls = QHBoxLayout()
        button(controls, "稍后处理", dialog.reject)
        controls.addStretch()
        items = ()

        def update_selection():
            selected = any(
                table.item(i, 0).checkState() == Qt.CheckState.Checked for i in range(len(items))
            )
            ignore.setEnabled(selected)
            save_selected.setEnabled(selected)

        def reload():
            nonlocal items
            items = queue.suggestions()
            table.blockSignals(True)
            table.setRowCount(len(items))
            for i, item in enumerate(items):
                pick = QTableWidgetItem()
                pick.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                pick.setCheckState(Qt.CheckState.Unchecked)
                table.setItem(i, 0, pick)
                cell = QTableWidgetItem(item.preview)
                table.setItem(i, 1, cell)
            table.blockSignals(False)
            table.resizeRowsToContents()
            update_selection()

        def decide(save):
            try:
                stale = False
                for i, item in enumerate(items):
                    if table.item(i, 0).checkState() == Qt.CheckState.Checked:
                        if not queue.decide(item, save):
                            stale = True
                reload()
                if stale:
                    QMessageBox.information(
                        dialog, "已跳过失效建议", "对应记录或权限已经改变，请核对最新内容。"
                    )
                if not items:
                    dialog.accept()
            except (ValueError, StorageError):
                QMessageBox.warning(dialog, "未能完成审核", "请重新打开个人记忆并核对。")
                dialog.reject()

        ignore = button(controls, "忽略所选", lambda: decide(False))
        save_selected = button(controls, "保存所选", lambda: decide(True))
        save_selected.setObjectName("primary")
        table.itemChanged.connect(update_selection)
        dialog.body.addLayout(controls)
        try:
            reload()
            dialog.exec()
        except StorageError:
            QMessageBox.warning(self, "暂时无法读取建议", "请稍后再试。")
        finally:
            dialog.deleteLater()
            self.refresh()

    def show_records(self):
        try:
            dialog = RecordsPanel(self, self.memory)
        except (ValueError, StorageError):
            QMessageBox.warning(self, "打开失败", "暂时无法读取经历与事实。")
            return
        dialog.exec()
        dialog.deleteLater()
        self.refresh()

    def show_long_term(self):
        try:
            dialog = LongTermPanel(self, self.memory)
            dialog.exec()
            dialog.deleteLater()
            self.refresh()
        except StorageError:
            QMessageBox.warning(self, "打开失败", "暂时无法读取记忆设置。")

    def show_portrait(self):
        try:
            dialog = PortraitPanel(self, self.memory.portrait)
            dialog.exec()
            dialog.deleteLater()
        except StorageError:
            QMessageBox.warning(self, "无法打开", "暂时无法读取画像。")
        self.refresh()

    def reload(self, selected=None):
        if self.memory.background:
            count = self.memory.background.pending_count
            self.review.setText(f"资料建议 · {count}" if count else "资料建议")
        if self.records_button is not None:
            try:
                count = sum(item.status == "pending" for item in self.memory.records.list())
            except (StorageError, ValueError):
                # 故障提示由经历面板展示，资料、画像仍然可以操作。
                count = None
            self.records_button.setText(f"经历与事实 · {count} 待审" if count else "经历与事实")
        self.claims = ordered_claims(self.memory.list_claims())
        self.count.setText(f"{len(self.claims)} 项")
        self.count.setVisible(bool(self.claims))
        core = (
            {i.id for i in self.memory.long_term.list() if i.access == "core"}
            if self.memory.long_term
            else set()
        )
        current = 0
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self.claims))
            for i, claim in enumerate(self.claims):
                if selected == claim.id:
                    current = i
                permission = (
                    "仅本机"
                    if claim.policy == SharePolicy.LOCAL
                    else "核心记忆"
                    if claim.id in core
                    else "按需使用"
                )
                self.table.setItem(i, 0, claim_item(claim, permission))
            if self.claims:
                self.table.setCurrentCell(current, 0)
        self.select_row(self.table.currentRow())

    def select_row(self, row):
        self.claim = self.claims[row] if row >= 0 else None
        self.sources.clear()
        for control in (self.forget, self.policy, self.edit):
            control.setVisible(bool(self.claim) and not self.memory.temporary)
        evidence = self.claim.evidence if self.claim else ()
        self.sources.setVisible(len(evidence) > 1)
        self.source_text.setVisible(len(evidence) == 1)
        self.heading.setVisible(bool(evidence))
        if self.memory.temporary:
            self.note.setText("临时对话只可查看，请在普通对话中修改。")
        elif self.claim:
            self.note.setText("更正、忘记或设为仅本机后，相关旧问答保留，不再自动发送。")
        else:
            self.note.setText("在普通对话里告诉助手你的称呼、专业或学习偏好。")
        if self.claim:
            self.policy.setText(
                "改为按需使用" if self.claim.policy == SharePolicy.LOCAL else "设为仅本机"
            )
        for entry in evidence:
            when = entry.recorded_at.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
            title = f"版本 {entry.version}  ·  {ORIGINS[entry.origin]}  ·  {when}"
            if entry.origin == "chat":
                if entry.turn_id:
                    title += f"  ·  问答 #{entry.turn_id}"
                else:
                    title += "  ·  原会话已删除" if entry.archived_at else "  ·  原话未归档"
            self.sources.addItem(title)
        self.source_text.setText(self.sources.currentText() if len(evidence) == 1 else "")
        self.select_source(self.sources.currentIndex())

    def select_source(self, index):
        self.sources.setToolTip(self.sources.currentText())
        available = index >= 0 and bool(self.claim.evidence[index].turn_id)
        self.original.setVisible(available)
        self.original.setEnabled(available)

    def open_original(self):
        entry = self.claim.evidence[self.sources.currentIndex()]
        try:
            question = self.memory.source_question(self.claim, entry.id)
        except (StorageError, StaleClaim):
            question = None
        if question is None:
            QMessageBox.warning(self, "来源不可用", "记忆或原对话已变化，请重新打开个人记忆。")
            return
        dialog = Panel(self, "我的原话", "chat-text")
        dialog.info(f"本机问答 #{entry.turn_id}  ·  仅显示你发出的消息，可能包含同一轮的其他内容。")
        view = PlainEdit(question)
        view.setObjectName("record")
        view.setReadOnly(True)
        dialog.body.addWidget(view)
        dialog.buttons()
        dialog.exec()
        dialog.deleteLater()

    def refresh(self, change=None):
        try:
            if change:
                change()
            self.reload(self.claim.id if self.claim else None)
        except (StorageError, StaleClaim):
            QMessageBox.warning(self, "操作未完成", "无法核对当前内容，请重新打开个人记忆。")
            self.reject()

    def edit_current(self):
        dialog = Correction(self, self.claim)
        dialog.exec()
        dialog.deleteLater()
        self.refresh()

    def toggle_policy(self):
        policy = SharePolicy.ASK if self.claim.policy == SharePolicy.LOCAL else SharePolicy.LOCAL
        self.refresh(lambda: self.memory.set_policy(self.claim, policy))

    def forget_current(self):
        dialog = Panel(self, "忘记此项", "trash")
        dialog.info(
            f"确认移除「{scope_name(self.claim)}」中的「{LABELS[self.claim.field]}」及其来源关联？"
        )
        dialog.info("保留其他记忆和聊天原文，相关旧问答不再自动发送。")
        if self.claim.only_on:
            dialog.info("删除这项单日例外后，该日会沿用已有的长期设置。")
        dialog.buttons("确认忘记", danger=True)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.refresh(lambda: self.memory.forget(self.claim))
        dialog.deleteLater()
