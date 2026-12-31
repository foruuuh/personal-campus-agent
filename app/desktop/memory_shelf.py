"""个人记忆侧栏。只读本机摘要，审核沿用已有服务的版本与权限校验。"""

from functools import partial

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.desktop.memory_panel import claim_summary, ordered_claims
from app.desktop.portrait_panel import PortraitPanel
from app.desktop.records_panel import KINDS, RecordsPanel
from app.desktop.theme import ACCENT, HEADER_HEIGHT, MUTED, glyph, label, tip_text
from app.desktop.widgets import button
from app.services.contracts import CATEGORIES, SharePolicy, StorageError, display


def _text(text, role, size=13):
    line = label(text, size, role=role)
    line.setWordWrap(True)
    line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    line.setAccessibleName(text)
    if any(line.fontMetrics().horizontalAdvance(token) > 250 for token in text.split()):
        line.setToolTip(tip_text(text))
    return line


def _action(row, text, callback, primary=False):
    btn = QPushButton(text, objectName="primary" if primary else "memoryAction")
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.clicked.connect(callback)
    row.addWidget(btn)
    return btn


def _review_card(title, context, content, review, *, update=False, inspect=False):
    card = QFrame(objectName="memoryProposal")
    body = QVBoxLayout(card)
    body.setContentsMargins(14, 13, 14, 13)
    body.setSpacing(7)
    body.addWidget(_text(title, "itemTitle", 14))
    if context:
        body.addWidget(_text(context, "memoryMeta", 12))
    if content:
        quote = QHBoxLayout()
        quote.setSpacing(10)
        quote.addWidget(QFrame(objectName="memoryProposalMark"))
        quote.addWidget(_text(content, "memoryProposedText"), 1)
        body.addLayout(quote)
    controls = QHBoxLayout()
    controls.setSpacing(10)
    if inspect:
        _action(controls, "核对画像", review, True)
    else:
        _action(controls, "更新" if update else "记住", partial(review, True), True)
        _action(controls, "忽略", partial(review, False))
    controls.addStretch()
    body.addSpacing(2)
    body.addLayout(controls)
    return card


class MemoryShelf(QFrame):
    closeRequested = Signal()
    manageRequested = Signal()
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, objectName="memoryShelf")
        self.session = None
        layout = QVBoxLayout(self)
        # 左侧留出 1px，标题栏不盖住分隔线。
        layout.setContentsMargins(1, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame(objectName="memoryHeader")
        header.setFixedHeight(HEADER_HEIGHT)
        top = QHBoxLayout(header)
        top.setContentsMargins(20, 0, 12, 0)
        top.setSpacing(9)
        top.addWidget(glyph("brain", ACCENT, 21))
        top.addWidget(label("个人记忆", role="memoryTitle"))
        top.addStretch()
        self.close_button = button("x", "", "收起个人记忆", self.closeRequested.emit, color=MUTED)
        top.addWidget(self.close_button)
        layout.addWidget(header)

        nav = QFrame(objectName="memoryTabs")
        bar = QHBoxLayout(nav)
        bar.setContentsMargins(3, 3, 3, 3)
        bar.setSpacing(0)
        self.tabs = QButtonGroup(self)
        for index, title in enumerate(("关于我", "经历", "待审核")):
            tab = QPushButton(title, objectName="memoryTab")
            tab.setCheckable(True)
            tab.setCursor(Qt.CursorShape.PointingHandCursor)
            self.tabs.addButton(tab, index)
            tab.setChecked(index == 0)
            bar.addWidget(tab, 1)
        self.tabs.idClicked.connect(lambda: self.reload(self.session))
        padding = QVBoxLayout()
        padding.setContentsMargins(20, 16, 20, 10)
        padding.addWidget(nav)
        layout.addLayout(padding)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        self.manage = button(
            "gear",
            "管理全部记忆",
            "管理资料、来源与使用权限",
            self.manageRequested.emit,
            role="memoryManage",
            color=MUTED,
            size=17,
        )
        footer = QHBoxLayout()
        footer.setContentsMargins(12, 6, 12, 12)
        footer.addWidget(self.manage)
        footer.addStretch()
        layout.addLayout(footer)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.closeRequested.emit()
            return
        super().keyPressEvent(event)

    def reload(self, session):
        changed = session is not self.session
        self.session = session
        page = QWidget()
        self.items = QVBoxLayout(page)
        self.items.setContentsMargins(19, 6, 19, 16)
        self.items.setSpacing(10)
        self._topics = {}
        self.tabs.button(2).setText("待审核")
        if changed:
            self.tabs.button(0).setChecked(True)
        try:
            if session and not session.temporary:
                self._populate(changed)
            elif session:
                self._empty("临时对话不使用个人记忆")
        except (StorageError, ValueError):
            self._empty("暂时无法读取记忆，请稍后重试")
        self.items.addStretch()
        # 用户点击审核按钮时会重建本页，等本次点击信号返回再销毁旧控件。
        if old := self.scroll.takeWidget():
            old.setEnabled(False)
            old.deleteLater()
        self.scroll.setWidget(page)

    def _populate(self, initial):
        session = self.session
        records = session.records.list() if session.records else ()
        portraits = session.portrait.entries() if session.portrait else ()
        if session.portrait and (any(r.scope for r in records) or any(p.scope for p in portraits)):
            self._topics = {t.id: t.name for t in session.portrait.topics()}
        pending = [r for r in records if r.status == "pending"]
        pending_series = {r.series for r in pending}
        checks = [p for p in portraits if p.basis == "pending" and p.id not in pending_series]
        count = len(pending) + len(checks)
        if session.background:
            count += session.background.pending_count
        if initial and count:
            self.tabs.button(2).setChecked(True)
        index = self.tabs.checkedId()
        if index == 0:
            self._profile(portraits)
        elif index == 1:
            portrait_series = {p.id for p in portraits}
            for r in records:
                if r.status == "active" and r.series not in portrait_series:
                    meta = KINDS[r.kind] + (f"  ·  {r.day}" if r.day else "")
                    self._entry(r.title, meta + self._scope(r), r.content)
            if not self.items.count():
                self._empty("还没有记录的经历或事实")
            self._link("查看经历与历史版本", self._open_records)
        else:
            suggestions = session.background.suggestions() if session.background else ()
            count = len(pending) + len(checks) + len(suggestions)
            self._reviews(records, pending, checks, suggestions)
            if not count:
                self._empty("暂无待审核的记忆")
        if count:
            self.tabs.button(2).setText(f"待审核 {count}")

    def _scope(self, item):
        if item.local_only:
            return "  ·  仅本机"
        if item.scope:
            return f"  ·  专题「{self._topics.get(item.scope, '原专题')}」"
        return ""

    def _empty(self, text):
        self.items.addStretch()
        note = label(text, 13, MUTED)
        note.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.items.addWidget(note)

    def _entry(self, title, meta, detail=""):
        if self.items.count():
            self.items.addWidget(QFrame(objectName="line"))
        lines = QVBoxLayout()
        lines.setSpacing(4)
        lines.addWidget(_text(title, "itemTitle", 14))
        lines.addWidget(_text(meta, "memoryMeta", 12))
        if detail and title != detail:
            lines.addWidget(_text(detail, "memoryDetail"))
        self.items.addLayout(lines)

    def _link(self, text, action):
        link = button("caret-right", text, text, action, role="memoryManage", size=14)
        align = (
            Qt.AlignmentFlag.AlignHCenter
            if self.items.itemAt(0).spacerItem()
            else Qt.AlignmentFlag.AlignLeft
        )
        self.items.addWidget(link, 0, align)

    def _profile(self, portraits):
        for claim in ordered_claims(self.session.list_claims()):
            value, meta = claim_summary(claim)
            if claim.policy == SharePolicy.LOCAL:
                meta += "  ·  仅本机"
            self._entry(value, meta)
        disabled = self.session.portrait.disabled() if portraits else ()
        for item in portraits:
            if item.basis == "pending":
                continue
            meta = CATEGORIES[item.category] + self._scope(item)
            if item.category in disabled:
                meta += "  ·  已停用"
            self._entry(display(item), meta)
        if not self.items.count():
            self._empty("暂无个人资料与偏好")
        if self.session.portrait:
            self._link("管理个人画像", self._open_portrait)

    def _reviews(self, records, pending, checks, suggestions):
        active = {r.series: r for r in records if r.status == "active"}
        for r in pending:
            old = active.get(r.series)
            context = f"原来  {old.content}" if old else "新记忆"
            self.items.addWidget(
                _review_card(
                    r.title,
                    context + self._scope(r),
                    r.content,
                    partial(self._decide, self.session.records.review, r),
                    update=bool(old),
                )
            )
        for item in suggestions:
            self.items.addWidget(
                _review_card(
                    "资料建议",
                    "",
                    item.preview,
                    partial(self._decide, self.session.background.decide, item),
                )
            )
        for item in checks:
            self.items.addWidget(
                _review_card(
                    CATEGORIES[item.category],
                    "待核实" + self._scope(item),
                    display(item),
                    partial(self._open_portrait, item.id),
                    inspect=True,
                )
            )

    def _decide(self, decide, item, accept):
        try:
            if decide(item, accept) is False:
                raise ValueError
        except (StorageError, ValueError):
            QMessageBox.warning(self, "未完成审核", "记录可能已变化，请核对后再试。")
        self.reload(self.session)
        self.changed.emit()

    def _open_portrait(self, focus=None):
        self._open(lambda: PortraitPanel(self, self.session.portrait), focus)

    def _open_records(self):
        self._open(lambda: RecordsPanel(self, self.session))

    def _open(self, create, focus=None):
        try:
            dialog = create()
            if focus:
                dialog.reload(focus=focus)
            dialog.exec()
            dialog.deleteLater()
        except (StorageError, ValueError):
            QMessageBox.warning(self, "暂时无法打开", "请重新打开个人记忆。")
        self.reload(self.session)
        self.changed.emit()
