"""桌面和聊天共用的一次性提醒。应用退出后不恢复，也不保存出行记录。"""

from dataclasses import dataclass
from threading import Lock
from time import time

from .route import ShuttleError, Snapshot, Trip


@dataclass(frozen=True)
class Booking:
    trip: Trip
    meters: int
    expires: float

    @property
    def description(self):
        when = f"提前 {self.meters} 米" if self.meters else "到站附近"
        return f"{self.trip.title} · {when}"


class ShuttleWatch:
    def __init__(self, clock=time):
        self.clock = clock
        self._lock = Lock()
        self._active = None
        self._previous = {}
        self._closed = False

    @property
    def active(self) -> Booking | None:
        with self._lock:
            return self._active

    def change(
        self, expected: Booking | None, trip: Trip | None = None, meters=600, *, keep_expiry=False
    ):
        """确认期间另一处可能已经修改了预约。仅修改用户看到的那一份。"""
        if trip and (not trip.origin or (meters != 0 and not 50 <= meters <= 1200)):
            raise ShuttleError("请选择上车站和有效的提醒距离。")
        with self._lock:
            if (
                self._closed
                or self._active is not expected
                or (expected and self.clock() >= expected.expires)
            ):
                raise ShuttleError("提醒状态已变化，请重新查看。")
            self._previous.clear()
            expires = expected.expires if expected and keep_expiry else self.clock() + 1800
            self._active = Booking(trip, meters, expires) if trip else None
            return self._active

    def close(self):
        with self._lock:
            self._closed = True
            self._active = None
            self._previous.clear()

    def expire(self):
        with self._lock:
            if self._active and self.clock() >= self._active.expires:
                self._active = None
                self._previous.clear()
                return True
            return False

    def accept(self, booking: Booking, snapshot: Snapshot) -> str | None:
        """只接收本次预约发起后的请求。过期、已取消或重复的结果不触发。"""
        now = self.clock()
        with self._lock:
            if self._active is not booking or now >= booking.expires:
                return None
            candidates = snapshot.arrivals(booking.trip, now)
            for row in candidates:
                bus, meters = row.bus, row.meters
                old = self._previous.get(bus.id)
                if old and bus.updated <= old[0]:
                    continue
                self._previous[bus.id] = (bus.updated, meters, bus.direction)
                approaching = bus.moving is True
                if old and bus.updated - old[0] <= 35:
                    if old[2] != bus.direction:
                        continue
                    traveled = old[1] - meters
                    # GPS 抖动、掉头、跳点或静止不应触发。站旁 45 米会归零。
                    minimum = 3 if bus.moving else 20
                    approaching = minimum <= traveled < 50 + (bus.updated - old[0]) * 15
                if not approaching or meters > booking.meters:
                    continue
                if meters > 0 and bus.moving is False:
                    continue
                if meters == 0 and (not old or old[1] == 0 or bus.updated - old[0] > 35):
                    continue
                self._active = None
                self._previous.clear()
                where = booking.trip.origin
                distance = f"距{where}{row.distance}" if meters else f"已到{where}附近"
                return f"{bus.name} · {bus.direction} · {distance}，请留意来车"
        return None
