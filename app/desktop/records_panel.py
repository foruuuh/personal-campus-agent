"""经历与事实。列表只读取记忆，原话由用户单独点开。"""

from datetime import UTC

from PySide6.QtCore import QDate, QLocale, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDateEdit,
    QDialog,
    QHBoxLayout,
    QMessageBox,
    QTableWidgetItem,
)

from app.desktop.dialogs import FieldForm, Panel, RecordTable, button, choices
from app.desktop.menus import LineEdit, PlainEdit, use_step_menu
from app.desktop.rows import Row, install_rows
from app.desktop.theme import MUTED, icon, label, style_calendar, tip_text
from app.services.contracts import StaleClaim, StorageError

KINDS = {"episode": "经历", "fact": "事实"}
STATES = {"active": "当前", "pending": "待审核", "past": "历史版本"}


def record_cells(item):
    kind, status = KINDS[item.kind], STATES[item.status]
    day = item.day.isoformat() if item.day else ""
    parts = [kind]
    if day:
        parts.append(day)
    if item.local_only:
        parts.append("仅本机")
    if item.version > 1 or item.status == "past":
        parts.append(f"第 {item.version} 版")
    subtitle = "  ·  ".join(parts)
    row = Row(
        item.title,
        subtitle,
        status,
        tone="accent" if item.status == "pending" else "muted",
        muted=item.status == "past",
    )
    title = QTableWidgetItem(item.title)
    title.setData(Qt.ItemDataRole.UserRole, row)
    title.setData(Qt.ItemDataRole.AccessibleTextRole, f"{item.title}，{subtitle}，{status}")
    title.setToolTip(tip_text(item.title))
    fields = (kind, day or "—", f"v{item.version}", status)
    return (title, *(QTableWidgetItem(text) for text in fields))


class RecordEditor(Panel):
    def __init__(self, parent, item=None):
        super().__init__(parent, "更新记忆" if item else "添加记忆", "pencil-simple")
        self.resize(500, 520)
        self.previous = item
        self.store = parent.store
        kind = item.kind if item else parent.kind.currentData()
        self.kind = choices(KINDS, kind if kind in KINDS else None)
        self.kind.setDisabled(item is not None)
        self.title = LineEdit(item.title if item else "")
        self.title.setPlaceholderText("简短标题，最多 80 字")
        self.content = PlainEdit(item.content if item else "")
        self.content.setObjectName("record")
        self.content.setPlaceholderText("记录重要的经历、决定或事实，最多 500 字")
        self.content.setMinimumHeight(110)
        self.day = QDateEdit()
        self.day.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 31))
        self.day.setLocale(QLocale("zh_CN"))
        self.day.setCalendarPopup(True)
        style_calendar(self.day.calendarWidget())
        use_step_menu(self.day)
        self.day.setDisplayFormat("yyyy/MM/dd  ddd")
        self.day.setDate(QDate(item.day) if item and item.day else QDate.currentDate())
        self.day.setAccessibleName("事件日期")
        self.dated = QCheckBox("指定日期")
        self.dated.setChecked(bool(item and item.day))
        self.day.setEnabled(self.dated.isChecked())
        self.dated.toggled.connect(self.day.setEnabled)
        line = QHBoxLayout()
        line.setSpacing(12)
        line.addWidget(self.dated)
        line.addWidget(self.day)
        line.addStretch()
        form = FieldForm()
        form.add_field("类型", self.kind)
        form.add_field("标题", self.title)
        form.add_field("内容", self.content)
        form.add_field("日期", line)
        self.body.addLayout(form, 1)
        scope = parent.scope_name(item) if item else "所有会话"
        self.local = self.setting(
            "仅在本机查看",
            f"关闭时，助手可在「{scope}」中按需使用这条记忆。",
            item.local_only if item else False,
        )
        if item and any(r.series == item.series and r.status == "pending" for r in parent.records):
            self.info("本次更新将替代这条记忆尚未审核的建议。")
        self.buttons("保存新版本" if item else "保存")
        self.title.setFocus()

    def accept(self):
        try:
            self.store.save(
                self.kind.currentData(),
                self.title.text().strip(),
                self.content.toPlainText().strip(),
                day=self.day.date().toPython() if self.dated.isChecked() else None,
                previous=self.previous,
                local_only=self.local.isChecked(),
            )
        except StaleClaim:
            QMessageBox.warning(self, "内容已变化", "请核对最新版本后再更新。")
            self.parent().reload()
            self.reject()
            return
        except ValueError as exc:
            QMessageBox.warning(self, "请核对记忆", str(exc))
            return
        except StorageError:
            QMessageBox.warning(self, "保存失败", "暂时无法更新记忆，请稍后再试。")
            return
        super().accept()


class RecordsPanel(Panel):
    def __init__(self, parent, session):
        super().__init__(parent, "经历与事实", "book-open")
        self.resize(740, 612)
        self.setMinimumWidth(600)
        self.store = session.records
        self.topics = {t.id: t.name for t in session.portrait.topics()} if session.portrait else {}
        self.summary = label("", 13, MUTED)
        self.top.addWidget(self.summary)
        add = button(self.top, "添加记忆", lambda: self.edit())
        add.setIcon(icon("plus", "inverse"))
        add.setObjectName("primary")
        row = QHBoxLayout()
        self.search = LineEdit()
        self.search.setObjectName("historySearch")
        self.search.setPlaceholderText("搜索标题或内容")
        self.search.setAccessibleName("搜索记忆")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self.filter_rows)
        row.addWidget(self.search, 1)
        self.kind = choices({"all": "全部类型", **KINDS})
        self.status = choices({"all": "全部状态", **STATES})
        self.kind.setAccessibleName("按类型筛选")
        self.status.setAccessibleName("按状态筛选")
        for box in (self.kind, self.status):
            box.setObjectName("organizerFilter")
            box.currentIndexChanged.connect(self.filter_rows)
            row.addWidget(box)
        self.body.addLayout(row)
        self.table = RecordTable(
            ["标题", "类型", "事件日期", "版本", "状态"],
            stretch=0,
            symbol="book-open",
            empty="暂无符合条件的记忆",
        )
        install_rows(self.table)
        self.table.setAccessibleName("经历与事实")
        self.table.currentCellChanged.connect(self.select_row)
        self.body.addWidget(self.table, 1)
        meta = QHBoxLayout()
        self.details = label("", 13, MUTED)
        self.details.setWordWrap(True)
        meta.addWidget(self.details, 1)
        self.reset_filters = button(meta, "清除筛选", self.reset_view)
        self.reset_filters.setObjectName("organizerLink")
        self.versions = QComboBox()
        self.versions.setObjectName("organizerSource")
        self.versions.setAccessibleName("查看关联版本")
        self.versions.activated.connect(self.show_version)
        meta.addWidget(self.versions)
        self.original = button(meta, "查看原话", self.open_original)
        self.body.addLayout(meta)
        self.preview = PlainEdit()
        self.preview.setObjectName("record")
        self.preview.setAccessibleName("记忆内容")
        self.preview.setReadOnly(True)
        self.preview.setFixedHeight(82)
        self.body.addWidget(self.preview)
        actions = QHBoxLayout()
        self.forget = button(actions, "忘记此项", self.remove)
        self.forget.setObjectName("forget")
        actions.addStretch()
        self.modify = button(actions, "更新", lambda: self.edit(self.item))
        self.ignore = button(actions, "忽略", lambda: self.review(False))
        self.approve = button(actions, "确认保存", lambda: self.review(True))
        self.approve.setObjectName("primary")
        button(actions, "完成", self.accept)
        self.body.addLayout(actions)
        self.reload()

    def reload(self):
        try:
            self.records = self.store.list()
        except (StorageError, ValueError):
            self.records = []
            QMessageBox.warning(self, "读取失败", "请稍后重新打开「经历与事实」。")
        count = sum(item.status == "pending" for item in self.records)
        self.summary.setText(f"{count} 条待审核" if count else "")
        self.filter_rows()

    def filter_rows(self):
        query = self.search.text().strip().casefold()
        self.rows = [
            item
            for item in self.records
            if self.kind.currentData() in ("all", item.kind)
            and self.status.currentData() in ("all", item.status)
            and query in f"{item.title} {item.content}".casefold()
        ]
        with QSignalBlocker(self.table):
            self.table.setRowCount(len(self.rows))
            for i, item in enumerate(self.rows):
                for j, cell in enumerate(record_cells(item)):
                    self.table.setItem(i, j, cell)
            if self.rows:
                self.table.setCurrentCell(0, 0)
        self.select_row(self.table.currentRow())

    def scope_name(self, item):
        return self.topics.get(item.scope, "专题会话") if item.scope else "所有会话"

    def clear_filters(self):
        with QSignalBlocker(self.search), QSignalBlocker(self.kind), QSignalBlocker(self.status):
            self.search.clear()
            self.kind.setCurrentIndex(0)
            self.status.setCurrentIndex(0)

    def reset_view(self):
        self.clear_filters()
        self.filter_rows()

    def show_version(self):
        key = self.versions.currentData()
        if not any(r.id == key for r in self.rows):
            self.clear_filters()
            self.filter_rows()
        for row, record in enumerate(self.rows):
            if record.id == key:
                self.table.setCurrentCell(row, 0)
                break

    def select_row(self, row):
        item = self.item = self.rows[row] if 0 <= row < len(self.rows) else None
        active = item is not None and item.status == "active"
        pending = item is not None and item.status == "pending"
        self.modify.setVisible(active)
        self.forget.setVisible(active)
        self.approve.setVisible(pending)
        self.ignore.setVisible(pending)
        self.original.setVisible(item is not None and item.source_id is not None)
        self.preview.setPlainText(item.content if item else "")
        self.preview.setVisible(item is not None)
        self.versions.clear()
        self.versions.hide()
        filtered = bool(self.search.text().strip() or self.kind.currentIndex() or self.status.currentIndex())
        self.reset_filters.setVisible(not item and filtered)
        if not item:
            self.details.setText("" if filtered else "点击「添加记忆」记录重要经历或决定。")
            return
        for r in self.records:
            if r.series == item.series:
                self.versions.addItem(f"第 {r.version} 版 · {STATES[r.status]}", r.id)
        self.versions.setCurrentIndex(self.versions.findData(item.id))
        self.versions.setVisible(self.versions.count() > 1)
        source = f"问答 #{item.source_id}" if item.source_id is not None else "无关联原话"
        mode = "仅本机" if item.local_only else self.scope_name(item)
        stamp = item.updated.replace(tzinfo=UTC).astimezone().strftime("%Y-%m-%d %H:%M")
        self.details.setText(f"{source}  ·  {mode}  ·  更新于 {stamp}")

    def open_original(self):
        try:
            text = self.store.original(self.item)
        except (StorageError, ValueError):
            text = None
        if not text:
            QMessageBox.information(self, "无法查看", "暂时找不到对应的原话。")
            return
        dialog = Panel(self, "我的原话", "chat-text")
        dialog.info("仅在本机查看。")
        view = PlainEdit(text)
        view.setObjectName("record")
        view.setReadOnly(True)
        dialog.body.addWidget(view)
        dialog.buttons()
        dialog.exec()
        dialog.deleteLater()

    def edit(self, item=None):
        dialog = RecordEditor(self, item)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.clear_filters()
            self.reload()
        dialog.deleteLater()

    def review(self, accept):
        try:
            self.store.review(self.item, accept)
        except (StorageError, ValueError):
            QMessageBox.warning(self, "审核失败", "请重新核对最新记录。")
        self.reload()

    def remove(self):
        item = self.item
        dialog = Panel(self, "忘记此项", "trash")
        dialog.info(f"确认忘记「{item.title}」及其所有版本？聊天原文仍保留。")
        dialog.buttons("确认忘记", danger=True)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            try:
                self.store.forget(item)
            except (StorageError, ValueError):
                QMessageBox.warning(self, "未能忘记", "请重新核对最新记录。")
            self.reload()
        dialog.deleteLater()
