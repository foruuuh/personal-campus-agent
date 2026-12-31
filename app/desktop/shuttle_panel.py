"""荔园小巴主页面。地图按需加载，本机提醒独立于网页和聊天的生命周期。"""

from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.desktop.theme import ACCENT, HEADER_HEIGHT, INK, MUTED, icon, shortcut, tip_text
from app.desktop.widgets import button, glyph, label
from app.services.contracts import CAMPUSES, CHINA, DIRECTIONS, ShuttleError


def _map(parent):
    from app.desktop.shuttle_map import ShuttleMap

    return ShuttleMap(parent)


def _choice(title):
    box = QComboBox()
    box.setAccessibleName(title)
    box.setToolTip(title)
    box.currentTextChanged.connect(
        lambda text: box.setToolTip(tip_text(f"{title} · {text}") if text else title)
    )
    box.setObjectName("shuttleChoice")
    box.setMinimumContentsLength(4)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return box


class ShuttlePanel(QWidget):
    alert = Signal(str)
    waiting = Signal(bool)
    dismissed = Signal()
    sidebar = Signal()

    def __init__(self, service):
        super().__init__()
        self.service = service
        self.web = None
        self.route = None
        self.booking = None
        self.route_job = None
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(0)
        head = QFrame(objectName="head")
        head.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(head)
        row.setContentsMargins(24, 0, 20, 0)
        row.setSpacing(7)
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
        row.addWidget(glyph("bus", ACCENT, 21))
        row.addWidget(label("荔园小巴", role="pageTitle"))
        row.addStretch()
        self.reload_btn = button(
            "arrows-clockwise",
            "刷新地图",
            "重新加载学校实时地图",
            self.reload,
            role="serviceAction",
            color=MUTED,
            size=16,
        )
        row.addWidget(self.reload_btn)
        row.addWidget(QFrame(objectName="divider"))
        self.remind = button(
            "bell",
            "到站提醒",
            "设置校园助手的本机提醒",
            self.toggle_form,
            role="primary",
            color="white",
            size=17,
        )
        row.addWidget(self.remind)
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
        self.column.addWidget(head)
        self._build_form()
        self.feedback = label("", 13, role="serviceStatus")
        self.feedback.setWordWrap(True)
        self.feedback.hide()
        self.column.addWidget(self.feedback)
        self.placeholder = QWidget()
        placeholder = QVBoxLayout(self.placeholder)
        placeholder.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        placeholder.setSpacing(10)
        mark = glyph("map-trifold", ACCENT, 30)
        mark.setObjectName("serviceMark")
        mark.setFixedSize(54, 54)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        placeholder.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        placeholder.addWidget(label("实时地图", 17, bold=True), 0, Qt.AlignmentFlag.AlignHCenter)
        self.loading = label("正在加载深大实时地图…", 13, MUTED)
        self.loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.loading.setWordWrap(True)
        placeholder.addWidget(self.loading)
        self.column.addWidget(self.placeholder, 1)
        # 定时器只收取后台线程的结果和检查聊天预约。没有预约时不轮询 GPS。
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def _build_form(self):
        self.requested_trip = None
        self.form = QFrame(objectName="shuttleForm")
        layout = QVBoxLayout(self.form)
        layout.setContentsMargins(24, 12, 24, 14)
        layout.setSpacing(10)
        self.travel = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.travel.setSpacing(10)
        self.campus = _choice("校区")
        for key, name in CAMPUSES.items():
            self.campus.addItem(name + "校区", key)
        self.origin = _choice("上车站")
        self.destination = _choice("下车站（可选）")
        self.direction = _choice("行驶方向")
        self.direction.addItem("自动判断", "")
        for name in DIRECTIONS.values():
            self.direction.addItem(name, name)
        # 窄窗时将站点整体移至第二行，保留站名和方向的可读宽度。
        for first, second, stretch in (
            (self.campus, self.direction, 2),
            (self.origin, self.destination, 3),
        ):
            pair = QGridLayout()
            pair.setVerticalSpacing(5)
            pair.setHorizontalSpacing(10)
            for column, box in ((0, first), (2, second)):
                pair.addWidget(label(box.accessibleName(), 12, MUTED), 0, column)
                pair.addWidget(box, 1, column)
                pair.setColumnStretch(column, 1)
            if first is self.origin:
                pair.addWidget(glyph("arrow-right", MUTED, 16), 1, 1)
            self.travel.addLayout(pair, stretch)
        layout.addLayout(self.travel)
        actions = QHBoxLayout()
        actions.setSpacing(10)
        actions.addWidget(label("提醒距离", 12, MUTED))
        self.meters = _choice("提醒距离")
        for meters in (0, 200, 400, 600, 800, 1000, 1200):
            self.meters.addItem(f"提前 {meters} 米" if meters else "到站附近", meters)
        self.meters.setCurrentIndex(3)
        self.meters.setMinimumWidth(136)
        actions.addWidget(self.meters)
        self.preview = label("", 13, INK)
        self.preview.setWordWrap(True)
        actions.addWidget(self.preview, 1)
        self.submit = QPushButton("开启提醒", objectName="primary")
        self.submit.setCursor(Qt.CursorShape.PointingHandCursor)
        self.submit.clicked.connect(self.book)
        actions.addWidget(self.submit)
        layout.addLayout(actions)
        hint = label("有效 30 分钟，仅提醒一次。请保持应用运行、电脑唤醒。", 12, MUTED)
        hint.setToolTip("切回聊天后，提醒仍在后台运行")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.campus.currentIndexChanged.connect(self.load_route)
        for choice in (self.origin, self.destination, self.direction):
            choice.currentIndexChanged.connect(self.update_trip)
        self.form.hide()
        self.column.addWidget(self.form)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        direction = QBoxLayout.Direction
        self.travel.setDirection(
            direction.TopToBottom if self.width() < 810 else direction.LeftToRight
        )

    def open_page(self):
        self.show()
        if self.web is None:
            self.reload()
        else:
            self.web.resume()

    def reload(self):
        self.loading.setText("正在加载深大实时地图…")
        self.loading.setToolTip("")
        self.placeholder.show()
        if not self.web:
            try:
                self.web = _map(self)
            except ImportError:
                self.loading.setText("缺少地图组件，仍可设置到站提醒。")
                self.loading.setToolTip("安装项目的 desktop 依赖后重新打开应用")
                return
            self.web.loadFinished.connect(self.map_loaded)
            self.column.addWidget(self.web, 1)
        self.web.hide()
        self.web.refresh()

    def map_loaded(self, ok):
        self.placeholder.setVisible(not ok)
        if ok:
            self.web.show()
        else:
            self.loading.setText("地图加载失败，可刷新或设置到站提醒。")

    def prefill(self, trip):
        if self.booking:
            self.show_feedback("已有到站提醒，可在这里查看当前路线。")
            return
        self._set_form(True)
        self.requested_trip = trip
        self.campus.blockSignals(True)
        self.campus.setCurrentIndex(self.campus.findData(trip.campus))
        self.campus.blockSignals(False)
        self.load_route()

    def leave(self):
        self.requested_trip = None
        self.hide()
        if self.web:
            self.web.pause()

    def toggle_form(self):
        if self.booking:
            try:
                self.service.cancel(self.booking)
            except ShuttleError as exc:
                self.show_feedback(str(exc))
            self.tick()
            return
        if self.form.isHidden():
            self.show_feedback("")
            self._set_form(True)
            self.load_route()
        else:
            self._set_form(False)

    def _set_form(self, opened):
        self.form.setVisible(opened)
        if self.booking:
            symbol, text, tip = "bell-slash", "取消提醒", "停止本次等车"
        elif opened:
            symbol, text, tip = "caret-up", "收起设置", "收起到站提醒设置"
        else:
            symbol, text, tip = "bell", "到站提醒", "设置到站提醒"
        self.remind.setIcon(icon(symbol, "white"))
        self.remind.setText("  " + text)
        self.remind.setAccessibleName(text)
        self.remind.setToolTip(tip)

    def load_route(self):
        if self.route_job:
            self.route_job.cancel()
        self.route = None
        self.origin.clear()
        self.destination.clear()
        self.origin.addItem("选择上车站", "")
        self.destination.addItem("不指定", "")
        self.preview.setText("正在加载站点…")
        self.submit.setEnabled(False)
        self.submit.setText("开启提醒")
        self.route_job = self.service.load_route(self.campus.currentData())
        self.timer.setInterval(200)

    def _route_ready(self):
        future, self.route_job = self.route_job, None
        try:
            self.route = future.result()
        except ShuttleError as exc:
            self.preview.setText(str(exc))
            self.submit.setText("重试")
            self.submit.setEnabled(True)
            return
        for name in self.route.stops:
            self.origin.addItem(name, name)
            self.destination.addItem(name, name)
        pending, self.requested_trip = self.requested_trip, None
        if pending and self.campus.currentData() == pending.campus:
            for box, value in (
                (self.origin, pending.origin),
                (self.destination, pending.destination),
                (self.direction, pending.direction),
            ):
                box.setCurrentIndex(max(0, box.findData(value)))
        self.update_trip()

    def trip(self):
        return self.route.trip(
            self.origin.currentData(), self.destination.currentData(), self.direction.currentData()
        )

    def update_trip(self):
        self.submit.setEnabled(False)
        if not self.route or not self.origin.currentData():
            self.preview.setText("请选择上车站")
            return
        try:
            trip = self.trip()
        except ShuttleError as exc:
            self.preview.setText(str(exc))
        else:
            via = self.route.ride(trip)
            self.preview.setText(
                f"{trip.direction} · 乘坐 {len(via)} 站" if via else trip.direction or "双向来车"
            )
            self.submit.setEnabled(True)

    def book(self):
        if not self.route:
            self.load_route()
            return
        try:
            self.service.book(self.trip(), self.meters.currentData())
        except ShuttleError as exc:
            self.preview.setText(str(exc))
        self.tick()

    def show_feedback(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def _status(self, text):
        end = datetime.fromtimestamp(self.booking.expires, CHINA).strftime("%H:%M")
        self.show_feedback(f"{self.booking.description}  ·  {end} 前有效  ·  {text}")

    def _sync_booking(self, current, finished):
        if current is not self.booking:
            self.booking = current
            self.waiting.emit(bool(current))
            self._set_form(False)
            if current:
                self._status(finished or "正在获取车辆位置…")
            else:
                self.show_feedback(finished)
        elif current and finished:
            self._status(finished)

    def tick(self):
        if self.route_job and self.route_job.done():
            self._route_ready()
        state = self.service.tick()
        self._sync_booking(state.booking, state.status)
        if state.alert:
            self.alert.emit(state.alert)
        interval = 200 if state.polling or self.route_job else 1000
        if interval != self.timer.interval():
            self.timer.setInterval(interval)

    def shutdown(self):
        self.timer.stop()
        if self.web:
            self.web.loadFinished.disconnect(self.map_loaded)
            self.web.stop()
            self.web.deleteLater()
            self.web = None
