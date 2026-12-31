"""体育场馆支付窗口。校方订单决定支付状态，网页跳转和关窗都不代表成功。"""

from PySide6.QtCore import QTimer, QUrl, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QDialog, QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QStackedLayout

from app.desktop.theme import ACCENT, MUTED, glyph, label
from app.services.auth import CampusAuthError
from app.services.contracts import PAID, UNPAID, PaymentPage, ORDERS_URL
from app.services.sports import SportsError


def make_view(parent):
    from app.desktop.payment_web import PaymentView

    return PaymentView(parent)


class PaymentDialog(QDialog):
    def __init__(self, parent, bookings, reference):
        super().__init__(parent)
        self.bookings = bookings
        self.reference = reference
        self.job = self.web = None
        self.opening = True
        self.setWindowTitle("体育场馆 · 校方支付")
        self.resize(min(parent.width(), 1000), min(parent.height(), 740))
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(18, 16, 18, 16)
        self.body.setSpacing(12)
        head = QHBoxLayout()
        head.addWidget(glyph("credit-card", ACCENT, 22))
        head.addWidget(label("校方支付", role="pageTitle"))
        head.addStretch()
        self.state = label("正在核对订单…", 13, bold=True, role="badge")
        head.addWidget(self.state)
        self.body.addLayout(head)
        self.summary = label("请在深圳大学官方页面核对金额并自行付款。", 14)
        self.summary.setWordWrap(True)
        self.body.addWidget(self.summary)
        self.placeholder = QFrame(objectName="paymentLoading")
        center = QVBoxLayout(self.placeholder)
        center.setContentsMargins(24, 24, 24, 24)
        center.setSpacing(14)
        center.addStretch()
        mark = glyph("credit-card", ACCENT, 30)
        mark.setFixedSize(54, 54)
        mark.setObjectName("softMark")
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        center.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        self.hint = label("正在打开校方支付窗口…", 16, MUTED, bold=True)
        self.hint.setWordWrap(True)
        center.addWidget(self.hint)
        center.addStretch()
        self.stage = QStackedLayout()
        self.stage.setStackingMode(QStackedLayout.StackingMode.StackAll)
        self.stage.addWidget(self.placeholder)
        self.body.addLayout(self.stage, 1)
        self.hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        actions = QHBoxLayout()
        actions.addStretch()
        self.retry = QPushButton("重新加载支付页", objectName="trace")
        self.retry.clicked.connect(self.reopen)
        self.official = QPushButton("在浏览器打开校方「我的预约」", objectName="trace")
        self.official.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(ORDERS_URL)))
        for button in (self.retry, self.official):
            button.setAutoDefault(False)
            button.hide()
            actions.addWidget(button)
        actions.addStretch()
        center.insertLayout(center.count() - 1, actions)
        self.slow = QTimer(self, singleShot=True)
        self.slow.timeout.connect(self.delayed)
        row = QHBoxLayout()
        self.note = label("关闭窗口不会取消预约。", 13, MUTED)
        self.note.setWordWrap(True)
        row.addWidget(self.note, 1)
        self.refresh = QPushButton("刷新支付状态", objectName="trace")
        self.refresh.clicked.connect(self.check)
        dismiss = QPushButton("关闭", objectName="primary")
        dismiss.clicked.connect(self.accept)
        for button in (self.refresh, dismiss):
            button.setAutoDefault(False)
            row.addWidget(button)
        self.body.addLayout(row)
        self.timer = QTimer(self)
        self.timer.setInterval(160)
        self.timer.timeout.connect(self.tick)
        self.finished.connect(self.stop)

    def showEvent(self, event):
        super().showEvent(event)
        if not self.timer.isActive():
            self.timer.start()
            self.check()

    def stop(self):
        self.timer.stop()
        self.discard_page()

    def discard_page(self):
        self.slow.stop()
        self.stage.setCurrentWidget(self.placeholder)
        self.retry.hide()
        self.official.hide()
        if self.web is not None:
            old, self.web = self.web, None
            old.stop()
            self.stage.removeWidget(old)
            old.hide()
            old.deleteLater()

    def delayed(self):
        if self.web is not None and self.stage.currentWidget() == self.placeholder:
            self.hint.setText("校方页面加载较慢，还在等待订单列表…")
            self.retry.show()

    def reveal(self):
        if self.sender() is not self.web or self.web is None:
            return
        self.slow.stop()
        self.retry.hide()
        self.official.hide()
        self.stage.setCurrentWidget(self.web)
        self.web.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.placeholder.hide()

    def page_failed(self, message):
        if self.sender() is not self.web:
            return
        self.show_error(message)

    def show_error(self, message):
        self.discard_page()
        self.placeholder.show()
        self.hint.setText(message)
        self.note.setText("未重复预约。请先核对支付状态，避免重复付款。")
        self.retry.show()
        self.official.show()

    def reopen(self):
        # 只重查原订单，校方仍确认可支付时才创建新网页。
        if self.job is not None:
            return
        self.discard_page()
        self.opening = True
        self.hint.setText("正在重新核对校方订单…")
        self.check()

    def check(self):
        if self.job is not None:
            return
        self.job = self.bookings.payment(self.reference, open_page=self.opening)
        self.timer.start(160 if self.job else 1300)
        self.refresh.setEnabled(not self.job)
        self.retry.setEnabled(not self.job)
        if not self.job:
            self.state.setText("正在等待场馆服务…")

    def tick(self):
        if self.job is None:
            self.check()
            return
        if not self.job.done():
            return
        job, self.job = self.job, None
        self.refresh.setEnabled(True)
        self.retry.setEnabled(True)
        self.timer.setInterval(10000)
        try:
            result = job.result()
        except (CampusAuthError, SportsError) as exc:
            self.hint.setText("请重新核对订单")
            self.state.setText("暂时无法核对")
            self.note.setText(str(exc))
            self.timer.stop()
            return
        except Exception:
            self.hint.setText("请重新核对订单")
            self.state.setText("订单查询失败")
            self.note.setText("请稍后刷新支付状态，或从「我的预约」重新打开。")
            self.timer.stop()
            return

        order = result.order if isinstance(result, PaymentPage) else result
        location = order.venue
        if order.court and order.court not in location:
            location += f"   {order.court}"
        self.summary.setText(
            f"{order.day}   {order.time}   ·   {location}   ·   {order.price or '金额以校方为准'}"
        )
        if order.status == PAID:
            self.state.setText("已支付 · 预约已生效")
            self.note.setText("已从校方订单核实，可以关闭窗口。")
        elif order.status != UNPAID or not order.payable:
            self.state.setText(order.status)
            self.note.setText("当前订单无需支付或已不可支付，请以校方记录为准。")
        else:
            self.state.setText("待支付")
            if self.opening and isinstance(result, PaymentPage):
                try:
                    self.web = make_view(self)
                    self.web.message.connect(self.note.setText)
                    self.web.content_ready.connect(self.reveal)
                    self.web.failed.connect(self.page_failed)
                    self.web.setFocusPolicy(Qt.FocusPolicy.NoFocus)
                    self.stage.addWidget(self.web)
                    self.stage.setCurrentWidget(self.placeholder)
                    self.placeholder.raise_()
                    self.hint.setText("正在加载校方订单页…")
                    self.slow.start(8000)
                    self.opening = False
                    self.web.open_order(result)
                except (ImportError, RuntimeError):
                    self.opening = False
                    self.show_error("校方窗口无法加载")
                    self.timer.stop()
            return
        self.timer.stop()
        self.refresh.setEnabled(False)
        self.discard_page()
        self.hint.setText(self.state.text())
        self.placeholder.show()
