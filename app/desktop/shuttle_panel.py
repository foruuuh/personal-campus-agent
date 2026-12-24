"""荔园小巴主页面。地图按需加载，本机提醒独立于网页和聊天的生命周期。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtWidgets import QComboBox, QFrame, QHBoxLayout, QPushButton, QVBoxLayout, QWidget

from app.campus.szu.shuttle import ShuttleService, ShuttleWatch
from app.campus.szu.shuttle.route import CAMPUSES, DIRECTIONS, ShuttleError
from app.campus.szu.shuttle.service import CHINA
from app.desktop.theme import HEADER_HEIGHT
from app.desktop.widgets import ACCENT, MUTED, button, glyph, label


def _map(parent):
    from app.desktop.shuttle_map import ShuttleMap

    return ShuttleMap(parent)


def _choice(title):
    box = QComboBox()
    box.setAccessibleName(title)
    box.setToolTip(title)
    box.setObjectName("shuttleChoice")
    box.setMinimumContentsLength(4)
    box.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
    return box


class ShuttlePanel(QWidget):
    alert = Signal(str)
    waiting = Signal(bool)
    dismissed = Signal()
    sidebar = Signal()

    def __init__(self):
        super().__init__()
        self.service = ShuttleService()
        self.watch = ShuttleWatch()
        self.web = None
        self.route = None
        self.booking = None
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shuttle")
        self.route_job = self.poll_job = None
        self.next_poll = self.failures = 0
        self.column = QVBoxLayout(self)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(0)
        head = QFrame(objectName="head")
        head.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(head)
        row.setContentsMargins(24, 0, 20, 0)
        row.setSpacing(10)
        row.addWidget(
            button(
                "list", "", "展开或收起侧栏  ⌘B", lambda: self.sidebar.emit(), color=MUTED, size=21
            )
        )
        row.addWidget(glyph("bus", ACCENT, 22))
        row.addWidget(label("荔园小巴", 18, bold=True))
        row.addStretch()
        self.reload_btn = button(
            "arrows-clockwise", "", "重新加载学校实时地图", self.reload, color=MUTED
        )
        row.addWidget(self.reload_btn)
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
        self.feedback = label("", 13, ACCENT)
        self.feedback.setWordWrap(True)
        self.feedback.setContentsMargins(22, 8, 22, 8)
        self.feedback.hide()
        self.column.addWidget(self.feedback)
        self.loading = label("正在加载深大实时地图…", 15, MUTED)
        self.loading.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.loading.setWordWrap(True)
        self.column.addWidget(self.loading, 1)
        # 定时器只收取后台线程的结果和检查聊天预约。没有预约时不轮询 GPS。
        self.timer = QTimer(self, interval=1000)
        self.timer.timeout.connect(self.tick)
        self.timer.start()

    def _build_form(self):
        self.form = QFrame(objectName="shuttleForm")
        layout = QVBoxLayout(self.form)
        layout.setContentsMargins(22, 13, 22, 13)
        layout.setSpacing(10)
        travel = QHBoxLayout()
        self.campus = _choice("校区")
        for key, name in CAMPUSES.items():
            self.campus.addItem(name + "校区", key)
        self.origin = _choice("上车站")
        self.destination = _choice("下车站（可选）")
        self.direction = _choice("行驶方向")
        self.direction.addItem("自动方向", "")
        for name in DIRECTIONS.values():
            self.direction.addItem(name, name)
        travel.addWidget(self.campus, 2)
        travel.addWidget(self.origin, 3)
        travel.addWidget(glyph("arrow-right", MUTED, 16))
        travel.addWidget(self.destination, 3)
        travel.addWidget(self.direction, 2)
        layout.addLayout(travel)
        actions = QHBoxLayout()
        self.meters = _choice("站距提醒阈值")
        for meters in (0, 200, 400, 600, 800, 1000, 1200):
            self.meters.addItem(f"提前 {meters} 米" if meters else "到站附近", meters)
        self.meters.setCurrentIndex(3)
        self.meters.setMinimumWidth(132)
        actions.addWidget(self.meters)
        self.preview = label("", 13, ACCENT)
        self.preview.setWordWrap(True)
        actions.addWidget(self.preview, 1)
        self.submit = QPushButton("开启提醒", objectName="primary")
        self.submit.clicked.connect(self.book)
        actions.addWidget(self.submit)
        layout.addLayout(actions)
        hint = label(
            "本机仅提醒一次，最多等 30 分钟。切回聊天仍有效，请保持应用运行和电脑唤醒。", 12, MUTED
        )
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.campus.currentIndexChanged.connect(self.load_route)
        for choice in (self.origin, self.destination, self.direction):
            choice.currentIndexChanged.connect(self.update_trip)
        self.form.hide()
        self.column.addWidget(self.form)

    def open_page(self):
        self.show()
        if self.web is None:
            self.reload()
        else:
            self.web.resume()

    def reload(self):
        self.loading.setText("正在加载深大实时地图…")
        self.loading.show()
        if not self.web:
            try:
                self.web = _map(self)
            except ImportError:
                self.loading.setText("缺少地图组件，请同步 desktop 依赖。上方到站提醒仍可使用。")
                return
            self.web.loadFinished.connect(self.map_loaded)
            self.column.addWidget(self.web, 1)
        self.web.hide()
        self.web.refresh()

    def map_loaded(self, ok):
        self.loading.setVisible(not ok)
        if ok:
            self.web.show()
        else:
            self.loading.setText(
                "学校实时地图暂时未能打开，请检查网络后点右上角刷新。\n仍可使用上方的到站提醒。"
            )

    def leave(self):
        self.hide()
        if self.web:
            self.web.pause()

    def toggle_form(self):
        if self.booking:
            try:
                self.watch.change(self.booking)
            except ShuttleError as exc:
                self.show_feedback(str(exc))
            self.tick()
            return
        if self.form.isHidden():
            self.show_feedback("")
            self.form.show()
            self.load_route()
        else:
            self.form.hide()

    def load_route(self):
        if self.route_job:
            self.route_job.cancel()
        self.route = None
        self.origin.clear()
        self.destination.clear()
        self.origin.addItem("选择上车站", "")
        self.destination.addItem("下车站（可选）", "")
        self.preview.setText("正在读取学校站点…")
        self.submit.setEnabled(False)
        self.submit.setText("开启提醒")
        self.route_job = self.pool.submit(self.service.route, self.campus.currentData())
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
        self.update_trip()

    def trip(self):
        return self.route.trip(
            self.origin.currentData(), self.destination.currentData(), self.direction.currentData()
        )

    def update_trip(self):
        self.submit.setEnabled(False)
        if not self.route or not self.origin.currentData():
            self.preview.setText("选择上车站，默认查看双向来车。")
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
            self.watch.change(None, self.trip(), self.meters.currentData())
        except ShuttleError as exc:
            self.preview.setText(str(exc))
        self.tick()

    def show_feedback(self, text):
        self.feedback.setText(text)
        self.feedback.setVisible(bool(text))

    def _status(self, text):
        end = datetime.fromtimestamp(self.booking.expires, CHINA).strftime("%H:%M")
        self.show_feedback(f"{self.booking.description}  ·  {end} 前有效  ·  {text}")

    def _sync_booking(self, finished="已取消到站提醒。"):
        current = self.watch.active
        if current is not self.booking:
            self.booking = current
            self.failures = self.next_poll = 0
            self.waiting.emit(bool(current))
            self.remind.setText("  取消提醒" if current else "  到站提醒")
            self.remind.setAccessibleName(self.remind.text().strip())
            self.remind.setToolTip("停止本次等车" if current else "设置校园助手的本机提醒")
            if current:
                self.form.hide()
                self._status("正在获取车辆位置…")
            else:
                self.show_feedback(finished)
        return current

    def tick(self):
        if self.route_job and self.route_job.done():
            self._route_ready()
        expired = self.watch.expire()
        current = self._sync_booking(
            "等待已满 30 分钟，到站提醒已结束。" if expired else "已取消到站提醒。"
        )
        if self.poll_job and self.poll_job.done():
            done, self.poll_job = self.poll_job, None
            if current and current is self.poll_booking:
                self._receive(done)
                current = self.watch.active
        if current and not self.poll_job and self.watch.clock() >= self.next_poll:
            self.poll_booking = current
            self.poll_job = self.pool.submit(self.service.snapshot, current.trip.campus)
        interval = 200 if self.poll_job or self.route_job else 1000
        if interval != self.timer.interval():
            self.timer.setInterval(interval)

    def _receive(self, future):
        try:
            snapshot = future.result()
            message = self.watch.accept(self.booking, snapshot)
            if message:
                stamp = datetime.fromtimestamp(self.watch.clock(), CHINA).strftime("%H:%M")
                self._sync_booking(f"{stamp}  ·  {message}，本次提醒已结束。")
                self.alert.emit(message)
                return
            rows = snapshot.arrivals(self.booking.trip, self.watch.clock())
            self._status(f"{rows[0].bus.name} {rows[0].distance}" if rows else "等待有效来车定位")
            self.failures = 0
        except ShuttleError as exc:
            self.failures = min(4, self.failures + 1)
            self._status(f"{exc} 将自动重试")
        self.next_poll = self.watch.clock() + min(60, 6 * 2**self.failures)

    def shutdown(self):
        self.timer.stop()
        self.watch.close()
        self.pool.shutdown(wait=False, cancel_futures=True)
        if self.web:
            self.web.loadFinished.disconnect(self.map_loaded)
            self.web.stop()
            self.web.deleteLater()
            self.web = None
