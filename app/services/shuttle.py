"""地图页和聊天共用的行程及提醒状态。客户端仅需定时读取快照。"""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime

from app.campus.szu.shuttle import ShuttleService, ShuttleWatch
from app.campus.szu.shuttle.route import ShuttleError
from app.campus.szu.shuttle.service import CHINA
from app.campus.szu.shuttle.watch import Booking


@dataclass(frozen=True)
class ShuttleState:
    booking: Booking | None
    status: str
    alert: str
    polling: bool


class CampusShuttle:
    def __init__(self):
        self.routes = ShuttleService()
        self.watch = ShuttleWatch()
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shuttle")
        self._job = self._poll_booking = self._booking = None
        self._next = self._failures = 0

    def load_route(self, campus):
        return self._pool.submit(self.routes.route, campus)

    def book(self, trip, meters):
        self.watch.change(None, trip, meters)

    def cancel(self, booking):
        self.watch.change(booking)

    def tick(self):
        expired = self.watch.expire()
        current = self.watch.active
        text = alert = ""
        if current is not self._booking:
            self._booking = current
            self._next = self._failures = 0
            text = (
                "正在获取车辆位置…"
                if current
                else "等待已满 30 分钟，到站提醒已结束。"
                if expired
                else "已取消到站提醒。"
            )
        if self._job and self._job.done():
            done, self._job = self._job, None
            if current and current is self._poll_booking:
                try:
                    snapshot = done.result()
                    alert = self.watch.accept(current, snapshot) or ""
                    if alert:
                        stamp = datetime.fromtimestamp(self.watch.clock(), CHINA).strftime("%H:%M")
                        text = f"{stamp}  ·  {alert}，本次提醒已结束。"
                        current = self._booking = None
                    else:
                        rows = snapshot.arrivals(current.trip, self.watch.clock())
                        text = (
                            f"{rows[0].bus.name} {rows[0].distance}" if rows else "等待有效来车定位"
                        )
                    self._failures = 0
                except ShuttleError as exc:
                    self._failures = min(4, self._failures + 1)
                    text = f"{exc} 将自动重试"
                self._next = self.watch.clock() + min(60, 6 * 2**self._failures)
        if current and not self._job and self.watch.clock() >= self._next:
            self._poll_booking = current
            self._job = self._pool.submit(self.routes.snapshot, current.trip.campus)
        return ShuttleState(current, text, alert, self._job is not None)

    def close(self):
        self.watch.close()
        self._pool.shutdown(wait=False, cancel_futures=True)
