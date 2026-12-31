"""聊天与场馆页面共用的单次预约确认卡。"""

from PySide6.QtCore import Qt, Signal, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QVBoxLayout,
    QPushButton,
    QSizePolicy,
    QTableWidgetItem,
    QHeaderView,
)

from app.desktop.dialogs import Panel, RecordTable, button
from app.desktop.theme import ACCENT, MUTED, glyph, label, tip_text
from app.services.contracts import BookingDecision, RULE_SECTIONS, RULE_SOURCE, ORDERS_URL


class BookingCard(QFrame):
    decided = Signal(object)

    def __init__(self, review):
        super().__init__(objectName="taskCard")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        self.closed = False
        self.review = review
        body = QVBoxLayout(self)
        body.setContentsMargins(1, 1, 1, 1)
        body.setSpacing(0)
        head = QFrame(objectName="scheduleHead")
        top = QHBoxLayout(head)
        top.setContentsMargins(17, 13, 17, 13)
        top.addWidget(glyph("basketball", ACCENT, 21))
        top.addWidget(label("取消预约" if review.cancel else "确认场馆预约", 16, bold=True))
        top.addStretch()
        top.addWidget(label(review.status or review.mode, 13, MUTED, bold=True))
        body.addWidget(head)
        details = QVBoxLayout()
        details.setContentsMargins(18, 14, 18, 14)
        details.setSpacing(10)
        title = label(
            review.location,
            15,
            bold=True,
        )
        title.setWordWrap(True)
        details.addWidget(title)
        line = QHBoxLayout()
        line.addWidget(glyph("calendar-blank", MUTED, 16))
        line.addWidget(label(review.day, 14))
        line.addSpacing(6)
        line.addWidget(glyph("clock", MUTED, 16))
        line.addWidget(label(review.time, 14))
        line.addStretch()
        reference = review.reference_price
        if review.price:
            fee = ("原价 " if review.cancel else "") + review.price
        elif reference:
            fee = f"参考价 {reference.amount}"
        else:
            fee = "以校方记录为准" if review.cancel else "以校方支付页为准"
        line.addWidget(label(fee, 14, ACCENT, bold=True))
        details.addLayout(line)
        if reference:
            source = label(
                f"参考 {reference.day} 同场地同时段的已付订单，金额以校方支付页为准。",
                12,
                MUTED,
            )
            source.setWordWrap(True)
            details.addWidget(source)
        if review.cancel:
            text = "确认后向学校申请取消预约。取消成功后会关闭提醒，并移除未改动的关联待办。退费以校方记录为准。"
        else:
            options = QHBoxLayout()
            self.task = QCheckBox("加入「待办」")
            self.task.setChecked(True)
            options.addWidget(self.task)
            options.addStretch()
            self.reminder = QComboBox()
            self.reminder.setAccessibleName("到场提醒")
            for minutes in (30, 15, 10, 60, None):
                self.reminder.addItem(f"提前 {minutes} 分钟提醒" if minutes else "不提醒", minutes)
            options.addWidget(self.reminder)
            details.addLayout(options)
            text = (
                "如需付款，确认后会打开校方支付页，请自行支付。预约生效后按所选设置添加待办和提醒。"
            )
        notice = label(text, 13, MUTED)
        notice.setWordWrap(True)
        details.addWidget(notice)
        body.addLayout(details)
        body.addWidget(QFrame(objectName="line"))
        buttons = QHBoxLayout()
        buttons.setContentsMargins(16, 10, 16, 10)
        buttons.setSpacing(8)
        buttons.addStretch()
        self.decline = QPushButton(
            "保留预约" if review.cancel else "暂不预约", objectName="todoCancel"
        )
        self.confirm = QPushButton(
            "确认取消预约" if review.cancel else "确认预约", objectName="primary"
        )
        for btn in (self.decline, self.confirm):
            btn.setAutoDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
            buttons.addWidget(btn)
        self.confirm.clicked.connect(lambda: self.finish(True))
        self.decline.clicked.connect(lambda: self.finish(False))
        body.addLayout(buttons)

    def finish(self, approved):
        if self.closed:
            return
        self.closed = True
        self.setDisabled(True)
        answer = None
        if approved:
            answer = (
                BookingDecision(False, None)
                if self.review.cancel
                else BookingDecision(self.task.isChecked(), self.reminder.currentData())
            )
        self.decided.emit(answer)


def ask_booking(parent, review):
    dialog = QDialog(parent)
    dialog.setWindowTitle("体育场馆")
    dialog.setFixedWidth(490)
    card = BookingCard(review)
    QVBoxLayout(dialog).addWidget(card)
    result = None

    def receive(value):
        nonlocal result
        result = value
        dialog.accept()

    card.decided.connect(receive)
    dialog.exec()
    dialog.deleteLater()
    return result


def show_orders(parent, orders):
    dialog = QDialog(parent)
    dialog.setWindowTitle("我的预约")
    dialog.resize(895, 470)
    layout = QVBoxLayout(dialog)
    layout.setContentsMargins(20, 18, 20, 18)
    layout.addWidget(label(f"我的预约  ·  {len(orders)} 条", role="pageTitle"))
    table = RecordTable(
        ["日期与时段", "场馆与场地", "费用", "状态", ""],
        stretch=1,
        symbol="basketball",
        empty="暂无预约记录",
    )
    table.horizontalHeader().setSectionResizeMode(4, QHeaderView.ResizeMode.Fixed)
    table.setColumnWidth(4, 198)
    table.setRowCount(len(orders))
    layout.addWidget(table)
    reference = None

    def select_order(ref, *, payment=False):
        nonlocal reference
        reference = ("payment", ref) if payment else ref
        dialog.accept()

    for i, o in enumerate(orders):
        for j, text in enumerate(
            (
                f"{o.day}  {o.time}",
                f"{o.sport} · {o.venue} {o.court}",
                o.price or ("以支付页为准" if o.payable else "未列出"),
                o.status,
            )
        ):
            cell = QTableWidgetItem(text)
            cell.setToolTip(tip_text(text))
            table.setItem(i, j, cell)
        if o.cancellable or o.payable:
            actions = QFrame()
            buttons = QHBoxLayout(actions)
            buttons.setContentsMargins(4, 2, 4, 2)
            buttons.setSpacing(4)
            if o.payable:
                pay = QPushButton("去支付", objectName="primary")
                pay.setAutoDefault(False)
                pay.clicked.connect(lambda _, ref=o.ref: select_order(ref, payment=True))
                buttons.addWidget(pay)
            if o.cancellable:
                btn = QPushButton("取消预约", objectName="todoCancel")
                btn.setAutoDefault(False)
                btn.clicked.connect(lambda _, ref=o.ref: select_order(ref))
                buttons.addWidget(btn)
            table.setCellWidget(i, 4, actions)
            table.setRowHeight(i, max(46, actions.sizeHint().height()))
    official = QPushButton("打开校方「我的预约」处理支付或退费")
    official.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(ORDERS_URL)))
    layout.addWidget(official)
    dialog.exec()
    dialog.deleteLater()
    return reference


def show_rules(parent):
    dialog = Panel(parent, "预约须知", "basketball")
    dialog.setFixedWidth(580)
    for title, text in RULE_SECTIONS:
        dialog.body.addWidget(QFrame(objectName="line"))
        row = QHBoxLayout()
        row.setSpacing(22)
        row.addWidget(label(title, role="fieldLabel"), 0, Qt.AlignmentFlag.AlignTop)
        details = label(text)
        details.setWordWrap(True)
        row.addWidget(details, 1, Qt.AlignmentFlag.AlignTop)
        dialog.body.addLayout(row)
    actions = QHBoxLayout()
    source = button(actions, "查看校方原文", lambda: QDesktopServices.openUrl(QUrl(RULE_SOURCE)))
    source.setObjectName("organizerLink")
    actions.addStretch()
    button(actions, "关闭", dialog.accept)
    dialog.body.addLayout(actions)
    dialog.exec()
    dialog.deleteLater()
