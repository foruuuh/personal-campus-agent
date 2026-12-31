"""体育场馆查询和预约页面。账号、验证码和查询任务均通过认证服务交互。"""

from datetime import datetime, timedelta
from itertools import groupby
from math import ceil
from threading import Event

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QComboBox,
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
from app.desktop.theme import ACCENT, HEADER_HEIGHT, MUTED, glyph, label, shortcut, tip_text
from app.desktop.widgets import button
from app.services import CampusSystem, StorageError
from app.services.auth import AuthKind, CampusAuthError
from app.services.sports import SportsError, SportsQuery


# 与场馆目录的缓存周期一致，切回页面时检查，不启用定时轮询。
SCHEDULE_TTL = timedelta(minutes=1)


def choice(name):
    box = QComboBox(objectName="shuttleChoice")
    box.setAccessibleName(name)
    box.currentTextChanged.connect(
        lambda text: box.setToolTip(tip_text(f"{name} · {text}") if text else name)
    )
    box.setMinimumContentsLength(3)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return box


def fill(box, options, selected=None):
    # 带占位符的 QComboBox 在添加第一项时不会自动选中；仅对空数据展示提示。
    box.setPlaceholderText("")
    box.clear()
    for key, text in dict(options).items():
        box.addItem(text, key)
    if (index := box.findData(selected)) >= 0:
        box.setCurrentIndex(index)
    if not box.count():
        box.setPlaceholderText("未提供")


def venue_header(venue):
    row = QHBoxLayout()
    row.addWidget(glyph("map-pin", ACCENT, 18))
    title = label(venue, 14, bold=True)
    title.setWordWrap(True)
    row.addWidget(title, 1)
    return row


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
            cell.setFixedHeight(60)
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
            elide = cell.fontMetrics().elidedText
            title = elide(name, Qt.TextElideMode.ElideRight, width)
            caption = elide(detail, Qt.TextElideMode.ElideRight, width)
            cell.setText(f"{title}\n{caption}")


class SportsPanel(QWidget):
    sidebar = Signal()
    account_requested = Signal()
    identity_changed = Signal()
    dismissed = Signal()
    auth_event = Signal(object)
    arrived = Signal(object)
    booking_done = Signal(object)
    payment_requested = Signal(str)

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.job = self.result = self.cancel_query = None
        self.requested_slot = None
        self._pending_open = None
        self._refresh_on_open = False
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
        row.setContentsMargins(18, 0, 18, 0)
        row.setSpacing(5)
        row.addWidget(
            button(
                "list",
                "",
                "展开或收起侧栏  " + shortcut("B"),
                lambda: self.sidebar.emit(),
                color=MUTED,
                size=21,
            )
        )
        row.addWidget(glyph("basketball", ACCENT, 21))
        row.addWidget(label("体育场馆", role="pageTitle"))
        row.addStretch()

        def action(symbol, name, hint, handler):
            control = button(
                symbol, name, hint, handler, role="serviceAction", color=MUTED, size=16
            )
            control.setText(name)
            row.addWidget(control)
            return control

        self.refresh = action("arrows-clockwise", "刷新", "刷新场馆与余量", self.reload)
        action("question", "须知", "预约须知", lambda: show_rules(self))
        self.account = action("user-circle", "账号", "管理校园账号", self.account_requested.emit)
        self.orders_btn = button(
            "calendar-blank",
            "我的预约",
            "查看订单、支付和取消预约",
            self.orders,
            role="primary",
            color="white",
            size=16,
        )
        row.addWidget(QFrame(objectName="divider"))
        row.addWidget(self.orders_btn)
        row.addWidget(
            button(
                "arrow-left",
                "返回聊天",
                "返回当前对话",
                lambda: self.dismissed.emit(),
                role="trace",
                size=16,
            )
        )
        body.addWidget(head)

        self.intro = QWidget()
        intro = QVBoxLayout(self.intro)
        card = QFrame(objectName="sportsCard")
        intro.addWidget(card, 0, Qt.AlignmentFlag.AlignCenter)
        center = QVBoxLayout(card)
        center.setContentsMargins(36, 30, 36, 30)
        center.setSpacing(10)
        mark = glyph("basketball", ACCENT, 30)
        mark.setObjectName("serviceMark")
        mark.setFixedSize(54, 54)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.intro_title = label("场地查询", role="pageTitle")
        self.intro_hint = label("", 13, MUTED)
        self.intro_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.intro_hint.setWordWrap(True)
        self.intro_hint.setFixedWidth(288)
        for control in (mark, self.intro_title, self.intro_hint):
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
        grid.setContentsMargins(24, 12, 24, 14)
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        self.campus, self.sport, self.mode, self.day = [
            choice(s) for s in ("校区", "运动项目", "预约方式", "开放日期")
        ]
        for i, box in enumerate((self.campus, self.sport, self.mode, self.day)):
            grid.addWidget(label(box.accessibleName(), 12, MUTED), 0, i)
            grid.addWidget(box, 1, i)
            grid.setColumnStretch(i, (4, 6, 3, 5)[i])
            box.activated.connect(self.change)
        body.addWidget(self.filters)
        self.info = label("", 13, MUTED)
        self.info.setWordWrap(True)
        self.info.setContentsMargins(24, 12, 24, 12)
        body.addWidget(self.info)
        self.results = QWidget()
        columns = QHBoxLayout(self.results)
        columns.setContentsMargins(24, 0, 24, 20)
        columns.setSpacing(16)
        side = QFrame(objectName="sportsCard")
        side.setFixedWidth(192)
        left = QVBoxLayout(side)
        left.setContentsMargins(8, 12, 8, 8)
        left.setSpacing(8)
        heading = QHBoxLayout()
        heading.setContentsMargins(7, 0, 7, 3)
        heading.addWidget(glyph("clock", ACCENT, 17))
        heading.addWidget(label("当日时段", 14, bold=True))
        heading.addStretch()
        self.slot_count = label("", 12, role="counter")
        heading.addWidget(self.slot_count)
        left.addLayout(heading)
        left.addWidget(QFrame(objectName="line"))
        self.times = TimeList(objectName="sportsTimes")
        self.times.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.times.setAccessibleName("校方时段")
        self.times.itemClicked.connect(self.select_time)
        self.times.itemActivated.connect(self.select_time)
        left.addWidget(self.times)
        self.empty_times = label("未获取到时段", 13, MUTED)
        self.empty_times.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_times.hide()
        left.addWidget(self.empty_times, 1)
        columns.addWidget(side)
        self.rooms = QScrollArea()
        self.rooms.setWidgetResizable(True)
        self.rooms.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.rooms.setFrameShape(QFrame.Shape.NoFrame)
        columns.addWidget(self.rooms, 1)
        body.addWidget(self.results, 1)
        self.show_table(False)

    def show_table(self, enabled):
        self.filters.setVisible(enabled)
        self.results.setVisible(enabled)
        self.intro.setVisible(not enabled)
        self.info.setVisible(enabled)

    def _set_status(self, text=""):
        self.info.setText(text)
        self.intro_hint.setText(
            text
            or (
                "查看订单、付款或取消预约"
                if self._pending_open == "orders"
                else "按校区、项目和日期查看场地余量"
            )
        )

    def open_page(self, *, sport="", query=None, orders=False):
        self.show()
        self.preferred_sport = sport
        self._refresh_on_open = False
        if self.result is not None:
            checked = self.result.checked_at
            now = datetime.now(checked.tzinfo)
            if now.date() != checked.date() or now - checked >= SCHEDULE_TTL:
                if not (orders or query or sport):
                    query = self.result.query
                    if query.day and query.day < now.date():
                        query = query.model_copy(update={"day": None, "time_range": None})
                self.result = None
                self._refresh_on_open = True
        self.requested_slot = query
        # 一次打开只消费一次查询。切回页面直接沿用本工作区已显示的场馆结果。
        self._pending_open = None
        if orders:
            self._pending_open = "orders"
        elif query or sport or self.result is None:
            self._pending_open = query or SportsQuery()
        if self.job or self.order_job:
            return
        self.show_table(self.result is not None)
        if self.result is None:
            self._set_status()
        self.connection_changed(ensure=True)

    def connection_changed(self, *, ensure=False):
        """账号中心负责共享会话，只在用户仍停留的页面续接只读操作。"""
        if not self.isVisible() or self.job or self.order_job:
            return
        try:
            status = self.service.status()
        except StorageError as exc:
            self._set_status(str(exc))
            return
        self.update_login(status)
        if status.busy or status.paused:
            return
        if not status.connected:
            if ensure and status.label and status.recoverable:
                self.window().campus_account.ensure_services()
            return
        pending, self._pending_open = self._pending_open, None
        if pending == "orders":
            self.order_request("orders", self.service.bookings.history())
        elif pending is not None:
            self._query(pending, refresh=self._refresh_on_open, interactive=False)

    def update_login(self, status=None):
        if status is None:
            try:
                status = self.service.status()
            except StorageError as exc:
                self._set_status(str(exc))
                return
        action = "查看预约" if self._pending_open == "orders" else "查询场地"
        self.intro_title.setText("我的预约" if self._pending_open == "orders" else "场地查询")
        if self.intro.isVisible() and not self.info.text():
            self._set_status()
        connecting = status.busy and not status.connected
        if connecting:
            caption = "正在连接…"
        elif status.connected:
            caption = action
        elif status.recoverable:
            caption = "重试连接" if status.paused else "连接并" + action
        else:
            caption = "登录并" + action
        self.login.setText("  " + caption)
        self.login.setToolTip(caption)
        self.login.setAccessibleName(caption)
        self.login.setEnabled(not (connecting or self.job or self.order_job))

    def leave(self):
        self._pending_open = None
        self.requested_slot = None
        self.preferred_sport = ""
        self.hide()
        self.window().campus_account.dismiss(self)
        if self.cancel_query:
            self.cancel_query.set()
            self.result = None

    def connecting(self, job, error=""):
        if job is not None:
            # 账号中心已经登记了手动续接，后台完成通知不再重复发起同一查询。
            self._pending_open = None
        self.job = job
        self.busy(job is not None)
        self._set_status(error)

    def default_query(self):
        if self.requested_slot:
            return self.requested_slot
        return self.result.query if self.result and not self.preferred_sport else SportsQuery()

    def reload(self):
        if self._pending_open == "orders":
            self.orders()
        else:
            self.request(self.default_query(), refresh=True)

    def auth_changed(self, event):
        if event.kind == AuthKind.STOPPED:
            self.result = None
            self.warning = ""
            self.times.clear()
            self.rooms.setWidget(QWidget())
            self.show_table(False)
            self._set_status()
        elif event.kind == AuthKind.CONNECTING and self.isVisible() and not self.job:
            self.update_login()
        elif event.kind == AuthKind.ACCOUNT:
            self.warning = event.warning
        elif event.kind == AuthKind.VERIFY:
            self.service.respond(event.request_id, None)

    def request(self, query, *, refresh=False):
        if self.job or self.order_job:
            return
        sport = self.preferred_sport

        def resume(window):
            if window.sports is self:
                self._query(query, refresh=refresh)
            else:
                window.open_sports(sport=sport, query=query)

        self.window().campus_account.connect_service(CampusSystem.SPORTS, resume, owner=self)

    def _query(self, query, *, refresh, interactive=True):
        self._pending_open = None
        cancel = Event()
        self.job = self.service.submit(
            query, interactive=interactive, refresh=refresh, cancelled=cancel
        )
        if self.job is None:
            self._set_status("场馆或校园账号正在使用中，请稍后刷新。")
            return
        self.warning = ""
        self.rooms.setWidget(QWidget())
        if not query.time_range:
            self.times.clear()
            self.times.show()
            self.empty_times.hide()
            self.slot_count.hide()
        self.cancel_query = cancel
        self.busy(True)
        self._set_status("正在查询余量…" if query.time_range else "正在查询开放时段…")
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
        self.identity_changed.emit()
        cancel, self.cancel_query = self.cancel_query, None
        if cancel and cancel.is_set():
            if self.isVisible():
                self.show_table(False)
                self._set_status()
                self.connection_changed(ensure=True)
            return
        try:
            result = job.result()
        except (SportsError, CampusAuthError) as exc:
            self.show_table(False)
            self.result = None
            self._set_status(str(exc))
            self.update_login()
            return
        except Exception:
            self.show_table(False)
            self.result = None
            self._set_status("未能获取体育场馆数据，请稍后刷新。")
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
            self.day.setPlaceholderText("选择日期")
            self.day.setCurrentIndex(-1)
        self.times.clear()
        if not query.day and result.catalog and result.dates and self.isVisible():
            warning = self.warning
            self._query(self.selection(), refresh=False, interactive=False)
            self.warning = warning
            return
        message = result.message
        if result.availability == "unavailable":
            message = f"{query.time_range or '所选日期'} 暂无可预约。{message}"
        elif not message:
            message = f"深圳时间 {result.checked_at:%H:%M} 更新  ·  以校方实时余量为准"
        self._set_status(self.warning or message)
        selected = None
        first_selectable = None
        self.slot_count.setText(str(len(result.slots)))
        self.slot_count.setVisible(bool(result.slots))
        self.times.setVisible(bool(result.slots))
        self.empty_times.setVisible(not result.slots)
        for slot in result.slots:
            selectable = slot.enabled is True and not slot.elapsed
            item = QListWidgetItem(f"{slot.time}   {slot.state}")
            item.setToolTip(tip_text(f"{slot.time} · {slot.state}"))
            item.setData(Qt.ItemDataRole.UserRole, slot.time)
            if not selectable:
                item.setFlags(Qt.ItemFlag.NoItemFlags)
            elif first_selectable is None:
                first_selectable = item
            self.times.addItem(item)
            if selectable and slot.courts is not None:
                selected = slot
                self.times.setCurrentItem(item)
        if first_selectable is not None and selected is None:
            self.times.scrollToItem(first_selectable, TimeList.ScrollHint.PositionAtTop)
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

    def _closed_day(self):
        result = self.result
        card = QFrame(objectName="sportsCard")
        row = QHBoxLayout(card)
        row.setContentsMargins(16, 14, 16, 14)
        row.setSpacing(10)
        row.addWidget(glyph("moon-stars", ACCENT, 20))
        title = label("当日场次已结束", 14, bold=True)
        title.setWordWrap(True)
        row.addWidget(title, 1)
        following = min((d for d in result.dates if d > result.query.day), default=None)
        if following:

            def show_next_day():
                self.day.setCurrentIndex(self.day.findData(following.isoformat()))
                self.change()

            row.addWidget(
                button(
                    "calendar-blank",
                    f"查看 {following:%m/%d} 时段",
                    "查询下一开放日的场次",
                    show_next_day,
                    role="trace",
                    color=ACCENT,
                )
            )
        return card

    def display(self, slot):
        panel = QWidget()
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        if not slot:
            names = dict.fromkeys(
                n for a in self.result.catalog if a.matches(self.selection()) for n in a.names
            )
            if names:
                layout.addWidget(label("运动场馆", 16, bold=True))
                card = QFrame(objectName="sportsCard")
                venues = QVBoxLayout(card)
                venues.setContentsMargins(16, 14, 16, 14)
                venues.setSpacing(12)
                for index, name in enumerate(names):
                    if index:
                        venues.addWidget(QFrame(objectName="line"))
                    venues.addLayout(venue_header(name))
                layout.addWidget(card)
            if self.result.slots and all(s.ended for s in self.result.slots):
                layout.addWidget(self._closed_day())
            else:
                hint = (
                    self.result.message
                    or {
                        "unchecked": "选择左侧时段查看余量",
                        "available": "选择左侧时段查看可约场地",
                        "unavailable": "暂无可选时段，可更换日期",
                        "unknown": "暂时无法确认余量",
                    }[self.result.availability]
                )
                if self.warning or not self.result.message:
                    text = label(hint, 13, MUTED)
                    text.setWordWrap(True)
                    layout.addWidget(text)
        else:
            count = sum(c.available is True for c in slot.courts)
            unknown = sum(c.available is None for c in slot.courts)
            summary = f"{count} 个场地可用" if slot.courts else "校方未返回场地"
            if unknown:
                summary = f"已确认 {count} 个可用，{unknown} 个待核实"
            heading = QHBoxLayout()
            heading.addWidget(label(slot.time, 17, bold=True))
            status = label(summary, 13, MUTED)
            status.setWordWrap(True)
            heading.addWidget(status, 1)
            layout.addLayout(heading)
            for venue, rows in groupby(slot.courts, key=lambda c: c.venue):
                card = QFrame(objectName="sportsCard")
                body = QVBoxLayout(card)
                body.setContentsMargins(16, 14, 16, 16)
                body.setSpacing(12)
                courts = list(rows)
                header = venue_header(venue)
                available = sum(c.available is True for c in courts)
                role = "courtCount" if available else "counter"
                header.addWidget(label(f"{available} / {len(courts)} 可用", 12, role=role))
                body.addLayout(header)
                body.addWidget(CourtGrid(courts, slot.time, self.prepare))
                layout.addWidget(card)
        layout.addStretch()
        self.rooms.setWidget(panel)

    def orders(self):
        def resume(window):
            if window.sports is self:
                self._pending_open = None
                self.order_request("orders", self.service.bookings.history())
            else:
                window.open_sports(orders=True)

        self.window().campus_account.connect_service(CampusSystem.SPORTS, resume, owner=self)

    def prepare(self, court, time):
        self.order_request(
            "preview", self.service.bookings.book(self.selection(time), court.venue, court.name)
        )

    def order_request(self, action, job):
        if job is None:
            self._set_status("校园账号或场馆正在使用中，请稍后重试。")
            return
        self.order_job = job
        self.action = action
        self.busy(True)
        self._set_status("正在核对校方订单…")
        job.add_done_callback(self.booking_done.emit)

    def order_result(self, job):
        if job is not self.order_job:
            return
        self.order_job = None
        self.busy(False)
        self.identity_changed.emit()
        self.update_login()
        try:
            value = job.result()
            self._set_status()
            if self.action == "receipt":
                self._set_status(value.text)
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
                    self._set_status("未提交变更。")
        except (SportsError, CampusAuthError) as exc:
            self._set_status(str(exc))
        except Exception:
            self._set_status("暂时无法核对结果，请查看校方「我的预约」。")
