"""体育场馆查询和预约页面。账号、验证码和查询任务均通过认证服务交互。"""

from itertools import groupby
from math import ceil

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.desktop.booking_card import ask_booking, show_rules, show_orders
from app.desktop.campus_account import LoginDialog, VerificationDialog
from app.desktop.theme import ACCENT, HEADER_HEIGHT, MUTED, glyph, label, shortcut, tip_text
from app.desktop.widgets import button
from app.services import StorageError
from app.services.auth import AuthKind, CampusAuthError
from app.services.sports import SportsError, SportsQuery


def choice(name):
    box = QComboBox(objectName="shuttleChoice")
    box.setAccessibleName(name)
    box.setMinimumContentsLength(3)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return box


def fill(box, options, selected=None):
    box.clear()
    for key, text in dict(options).items():
        box.addItem(text, key)
    if (index := box.findData(selected)) >= 0:
        box.setCurrentIndex(index)


class TimeList(QListWidget):
    def resizeEvent(self, event):
        super().resizeEvent(event)
        if item := self.currentItem():
            self.scrollToItem(item)


class CourtGrid(QWidget):
    """按容器实际宽度排布场地。窗口缩放只移动已有控件，不重新查询。"""

    def __init__(self, courts, time, prepare):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.grid = QGridLayout(self)
        self.grid.setContentsMargins(0, 0, 0, 0)
        self.grid.setSpacing(10)
        self.cells = []
        self.columns = 0
        for court in courts:
            if court.available and court.wid and court.venue_code:
                detail = f"{court.price or '查看费用'} · 预约"
                cell = QPushButton(objectName="openCourt")
                cell.setCursor(Qt.CursorShape.PointingHandCursor)
                cell.clicked.connect(lambda _, c=court: prepare(c, time))
            else:
                detail = {True: "可用", False: "不可用", None: "待核实"}[court.available]
                cell = label("", 13, role="closedCourt")
                cell.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell.setToolTip(tip_text(f"{court.venue} · {court.name} · {detail}"))
            cell.setAccessibleName(f"{court.name} {detail}")
            cell.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            cell.setFixedHeight(64)
            self.cells.append((cell, court.name, detail))
        self.arrange()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.arrange()

    def arrange(self):
        gap = self.grid.spacing()
        # 给每格留出 138–230 px，尽可能让末行和首行一样长。
        available = self.width() + gap
        capacity = max(1, available // (138 + gap))
        rows = max(1, ceil(len(self.cells) / capacity))
        columns = max(1, ceil(available / (230 + gap)), ceil(len(self.cells) / rows))
        if columns != self.columns:
            for col in range(max(columns, self.columns)):
                self.grid.setColumnStretch(col, int(col < columns))
            for i, (cell, _, _) in enumerate(self.cells):
                self.grid.removeWidget(cell)
                self.grid.addWidget(cell, i // columns, i % columns)
            self.columns = columns
        width = (self.width() + gap) // columns - gap - 14
        for cell, name, detail in self.cells:
            title = cell.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, width)
            cell.setText(f"{title}\n{detail}")


class SportsPanel(QWidget):
    sidebar = Signal()
    account_requested = Signal()
    dismissed = Signal()
    auth_event = Signal(object)
    arrived = Signal(object)
    booking_done = Signal(object)
    payment_requested = Signal(str)

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.job = self.verification = self.result = None
        self.requested_slot = None
        self.preferred_sport = ""
        self.warning = ""
        self.order_job = None
        self.booking_done.connect(self.order_result, Qt.ConnectionType.QueuedConnection)
        self.auth_event.connect(self.auth_changed, Qt.ConnectionType.QueuedConnection)
        self.arrived.connect(self.completed, Qt.ConnectionType.QueuedConnection)
        service.listener = self.auth_event.emit

        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(0)
        head = QFrame(objectName="head")
        head.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(head)
        row.setContentsMargins(22, 0, 20, 0)
        row.setSpacing(10)
        row.addWidget(
            button(
                "list",
                "",
                "展开或收起侧栏  " + shortcut("B"),
                lambda: self.sidebar.emit(),
                color=MUTED,
            )
        )
        row.addWidget(glyph("basketball", ACCENT, 23))
        row.addWidget(label("体育场馆", 18, bold=True))
        row.addStretch()
        self.refresh = button("arrows-clockwise", "", "刷新场馆与余量", self.reload, color=MUTED)
        self.orders_btn = button(
            "calendar-blank", "我的预约", "查看订单、支付和取消预约", self.orders, role="trace"
        )
        row.addWidget(self.orders_btn)
        row.addWidget(button("question", "", "预约须知", lambda: show_rules(self), color=MUTED))
        row.addWidget(self.refresh)
        self.account = button(
            "user-circle", "校园账号", "管理校园账号", self.account_requested.emit, role="trace"
        )
        row.addWidget(self.account)
        row.addWidget(
            button(
                "arrow-left",
                "返回聊天",
                "返回当前对话",
                lambda: self.dismissed.emit(),
                role="trace",
            )
        )
        body.addWidget(head)

        self.intro = QWidget()
        intro = QVBoxLayout(self.intro)
        card = QFrame(objectName="sportsCard")
        intro.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)
        center = QVBoxLayout(card)
        center.setContentsMargins(38, 32, 38, 32)
        center.setSpacing(14)
        mark = glyph("basketball", ACCENT, 32)
        mark.setObjectName("softMark")
        mark.setFixedSize(54, 54)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        for control in (
            mark,
            label("查找可用场地", 21, bold=True),
            label("登录校园账号，查看各校区的开放时段和剩余场地。", 14, MUTED),
        ):
            center.addWidget(control, 0, Qt.AlignmentFlag.AlignHCenter)
        self.login = button(
            "sign-in",
            "登录并查询",
            "登录校园账号",
            self.reload,
            role="primary",
            color="white",
        )
        center.addSpacing(6)
        center.addWidget(self.login, 0, Qt.AlignmentFlag.AlignHCenter)
        body.addWidget(self.intro, 1)

        self.filters = QFrame(objectName="shuttleForm")
        grid = QGridLayout(self.filters)
        grid.setContentsMargins(22, 14, 22, 16)
        grid.setHorizontalSpacing(12)
        self.campus, self.sport, self.mode, self.day = [
            choice(s) for s in ("校区", "运动项目", "预约方式", "开放日期")
        ]
        for i, box in enumerate((self.campus, self.sport, self.mode, self.day)):
            grid.addWidget(label(box.accessibleName(), 12, MUTED), 0, i)
            grid.addWidget(box, 1, i)
            grid.setColumnStretch(i, (4, 5, 3, 6)[i])
            box.activated.connect(self.change)
        body.addWidget(self.filters)
        self.info = label("", 13, MUTED)
        self.info.setWordWrap(True)
        self.info.setContentsMargins(22, 13, 22, 13)
        body.addWidget(self.info)
        self.results = QWidget()
        columns = QHBoxLayout(self.results)
        columns.setContentsMargins(20, 0, 20, 20)
        columns.setSpacing(14)
        side = QFrame(objectName="sportsCard")
        side.setFixedWidth(189)
        left = QVBoxLayout(side)
        left.setContentsMargins(10, 16, 10, 10)
        left.addWidget(label("  当日时段", 15, bold=True))
        self.times = TimeList(objectName="sportsTimes")
        self.times.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.times.setAccessibleName("校方时段")
        self.times.itemClicked.connect(self.select_time)
        self.times.itemActivated.connect(self.select_time)
        left.addWidget(self.times)
        columns.addWidget(side)
        self.rooms = QScrollArea()
        self.rooms.setWidgetResizable(True)
        self.rooms.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rooms.setFrameShape(QFrame.Shape.NoFrame)
        columns.addWidget(self.rooms, 1)
        body.addWidget(self.results, 1)
        self.show_table(False)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.account.setText("  校园账号" if self.width() >= 690 else "")

    def show_table(self, enabled):
        self.filters.setVisible(enabled)
        self.results.setVisible(enabled)
        self.intro.setVisible(not enabled)

    def open_page(self, *, sport="", query=None):
        self.show()
        if self.job or self.order_job:
            return
        self.preferred_sport = sport
        self.requested_slot = query
        try:
            if not self.service.needs_login():
                if query or sport:
                    self.request(query or SportsQuery(), refresh=True)
                else:
                    self.reload()
            else:
                self.show_table(False)
                self.info.clear()
        except StorageError as exc:
            self.info.setText(str(exc))

    def leave(self):
        self.requested_slot = None
        self.preferred_sport = ""
        self.hide()
        if self.job:
            self.service.stop(clear_session=False)
        if self.verification:
            self.verification.reject()

    def refresh_after_login(self):
        self.result = None
        self.show_table(False)
        self.request(self.requested_slot or SportsQuery(), refresh=True)

    def login_now(self):
        try:
            saved = self.service.status().remembered
        except StorageError as exc:
            self.info.setText(str(exc))
            return
        credentials = LoginDialog(self, remembered=saved).ask()
        if credentials:
            self.request(
                self.requested_slot or SportsQuery(), credentials=credentials, refresh=True
            )

    def reload(self):
        try:
            if self.service.needs_login():
                self.login_now()
            else:
                self.request(
                    self.requested_slot or (self.result.query if self.result else SportsQuery()),
                    refresh=True,
                )
        except StorageError as exc:
            self.info.setText(str(exc))

    def auth_changed(self, event):
        if event.kind == AuthKind.STOPPED:
            self.result = None
            self.warning = ""
            self.times.clear()
            self.rooms.setWidget(QWidget())
            self.show_table(False)
            self.info.clear()
        elif event.kind == AuthKind.ACCOUNT:
            self.warning = event.warning
        elif event.kind == AuthKind.VERIFY:
            if not self.isVisible() or not self.job:
                self.service.respond(event.request_id, None)
                return
            self.verification = dialog = VerificationDialog(self, event.image)

            def done(result):
                code = dialog.code.text().strip() if result == QDialog.DialogCode.Accepted else None
                self.service.respond(event.request_id, code)
                self.verification = None
                dialog.deleteLater()

            dialog.finished.connect(done)
            dialog.open()

    def request(self, query, **opts):
        if self.job:
            return
        self.warning = ""
        self.rooms.setWidget(QWidget())
        if not query.time_range:
            self.times.clear()
        self.job = self.service.submit(query, interactive=True, **opts)
        if self.job is None:
            self.info.setText("场馆或校园账号正在使用中，请稍后刷新。")
            return
        self.busy(True)
        self.info.setText("正在查询剩余场地…" if query.time_range else "正在连接深大体育场馆…")
        self.job.add_done_callback(self.arrived.emit)

    def busy(self, busy):
        for widget in (
            self.refresh,
            self.account,
            self.login,
            self.filters,
            self.times,
            self.rooms,
            self.orders_btn,
        ):
            widget.setDisabled(busy)

    def completed(self, job):
        if job is not self.job:
            return
        self.job = None
        self.busy(False)
        try:
            result = job.result()
        except (SportsError, CampusAuthError) as exc:
            self.show_table(False)
            self.result = None
            self.info.setText(str(exc))
            return
        except Exception:
            self.show_table(False)
            self.result = None
            self.info.setText("未能获取体育场馆数据，请稍后刷新。")
            return
        query = result.query
        self.requested_slot = None
        self.result = result
        self.show_table(True)
        fill(self.campus, ((a.campus, a.campus + "校区") for a in result.catalog), query.campus)
        preferred, self.preferred_sport = self.preferred_sport, ""
        if preferred and not query.sport:
            matches = [a for a in result.catalog if preferred in a.sport]
            if matches:
                activity = next(
                    (a for a in matches if a.campus == self.campus.currentData()), matches[0]
                )
                self.campus.setCurrentIndex(self.campus.findData(activity.campus))
                self.options(activity.sport, activity.mode)
            else:
                self.warning = f"校方目录暂未列出{preferred}，可切换其他项目。"
                self.options(None, None)
        else:
            self.options(query.sport, query.mode)
        fill(
            self.day,
            (
                (d.isoformat(), f"{d:%m/%d}  周{'一二三四五六日'[d.weekday()]}")
                for d in result.dates
            ),
            query.day.isoformat() if query.day else None,
        )
        if query.day and query.day not in result.dates:
            self.day.setCurrentIndex(-1)
        self.times.clear()
        if not query.day and result.catalog and result.dates and self.isVisible():
            warning = self.warning
            self.change()
            self.warning = warning
            return
        message = (
            result.message
            or f"数据更新于 {result.checked_at:%H:%M:%S}  ·  深圳时间，场地以校方实时结果为准"
        )
        self.info.setText(self.warning or message)
        selected = None
        for slot in result.slots:
            suffix = "" if slot.enabled else "  不可选" if slot.enabled is False else "  未知"
            item = QListWidgetItem(slot.time + suffix)
            item.setData(Qt.ItemDataRole.UserRole, slot.time)
            if not slot.enabled:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            self.times.addItem(item)
            if slot.courts is not None:
                selected = slot
                self.times.setCurrentItem(item)
        self.display(selected)

    def options(self, sport, mode):
        activities = [a for a in self.result.catalog if a.campus == self.campus.currentData()]
        fill(self.sport, ((a.sport, a.sport) for a in activities), sport)
        fill(
            self.mode,
            ((a.mode, a.mode) for a in activities if a.sport == self.sport.currentData()),
            mode,
        )

    def change(self):
        self.options(self.sport.currentData(), self.mode.currentData())
        self.request(self.selection())

    def selection(self, time=None):
        return SportsQuery(
            campus=self.campus.currentData(),
            sport=self.sport.currentData(),
            mode=self.mode.currentData(),
            day=self.day.currentData(),
            time_range=time,
        )

    def select_time(self, item):
        if item.flags() & Qt.ItemFlag.ItemIsEnabled:
            self.request(self.selection(item.data(Qt.ItemDataRole.UserRole)))

    def display(self, slot):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        if not slot:
            names = dict.fromkeys(
                n for a in self.result.catalog if a.matches(self.selection()) for n in a.names
            )
            layout.addWidget(label("运动场馆", 17, bold=True))
            for name in names:
                line = label(name, 15, role="sportsVenue")
                line.setWordWrap(True)
                layout.addWidget(line)
            if any(s.enabled for s in self.result.slots):
                hint = "选择左侧时段，查看各场馆实时余量。"
            else:
                hint = self.result.message or "当前没有可选时段。"
            text = label(hint, 14, MUTED)
            text.setWordWrap(True)
            layout.addWidget(text)
        else:
            count = sum(c.available is True for c in slot.courts)
            unknown = sum(c.available is None for c in slot.courts)
            summary = f"{count} 个场地可用" if slot.courts else "校方未返回场地"
            if unknown:
                summary = f"已确认 {count} 个可用，{unknown} 个待核实"
            heading = label(f"{slot.time}    ·    {summary}", 16, bold=True)
            heading.setWordWrap(True)
            layout.addWidget(heading)
            for venue, rows in groupby(slot.courts, key=lambda c: c.venue):
                card = QFrame(objectName="sportsCard")
                body = QVBoxLayout(card)
                body.setContentsMargins(16, 14, 16, 16)
                body.setSpacing(12)
                courts = list(rows)
                header = QHBoxLayout()
                title = label(venue, 15, bold=True)
                title.setWordWrap(True)
                header.addWidget(title, 1)
                available = sum(c.available is True for c in courts)
                header.addWidget(label(f"{available} / {len(courts)} 可用", 12, ACCENT))
                body.addLayout(header)
                body.addWidget(CourtGrid(courts, slot.time, self.prepare))
                layout.addWidget(card)
        layout.addStretch()
        self.rooms.setWidget(panel)

    def orders(self):
        self.order_request("orders", self.service.bookings.history())

    def prepare(self, court, time):
        self.order_request(
            "preview", self.service.bookings.book(self.selection(time), court.venue, court.name)
        )

    def order_request(self, action, job):
        if job is None:
            self.info.setText("校园账号或场馆正在使用中，请稍后重试。")
            return
        self.order_job = job
        self.action = action
        self.busy(True)
        self.info.setText("正在核对校方订单…")
        job.add_done_callback(self.booking_done.emit)

    def order_result(self, job):
        if job is not self.order_job:
            return
        self.order_job = None
        self.busy(False)
        try:
            value = job.result()
            self.info.clear()
            if self.action == "receipt":
                self.info.setText(value.text)
                self.rooms.setWidget(QWidget())
                self.times.clearSelection()
                if value.status == "pending_payment" and value.payment_ref:
                    self.payment_requested.emit(value.payment_ref)
            elif self.isVisible() and self.action == "orders":
                if ref := show_orders(self, value):
                    if isinstance(ref, tuple):
                        self.payment_requested.emit(ref[1])
                    else:
                        self.order_request("preview", self.service.bookings.cancel(ref))
            elif self.isVisible():
                decision = ask_booking(self, value.review)
                if decision:
                    self.order_request("receipt", self.service.bookings.decide(value, decision))
                else:
                    self.info.setText("未提交变更。")
        except (SportsError, CampusAuthError) as exc:
            self.info.setText(str(exc))
        except Exception:
            self.info.setText("暂时无法核对结果，请查看校方「我的预约」。")
