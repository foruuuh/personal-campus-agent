"""荔园小巴环线与站距。投影和歧义判定参考 AutoSZUWeb-macOS，见 NOTICE。"""

from dataclasses import dataclass
from itertools import pairwise
from math import cos, hypot, radians, sin

from pydantic import BaseModel, ConfigDict, Field

CAMPUSES = {"yuehai": "粤海", "lihu": "丽湖"}
DIRECTIONS = {"clockwise": "顺时针", "counterclockwise": "逆时针"}
CW, CCW = DIRECTIONS.values()


class ShuttleError(Exception):
    """只向界面和工具返回可公开的错误。"""


class Point(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Stop(Point):
    id: str = Field(min_length=1)
    name: str = Field(min_length=1, max_length=64)
    campusId: str


@dataclass(frozen=True)
class Bus:
    id: str
    name: str
    position: Point
    updated: float
    direction: str | None
    moving: bool | None
    forward: bool | None = None
    bearing: float | None = None


@dataclass(frozen=True)
class Trip:
    campus: str
    route_id: str
    origin: str = ""
    destination: str = ""
    direction: str = ""

    @property
    def title(self):
        end = f" → {self.destination}" if self.destination else ""
        return f"{CAMPUSES[self.campus]} · {self.origin}{end} · {self.direction or '双向'}"


@dataclass(frozen=True)
class Arrival:
    bus: Bus
    next_stop: str
    meters: float | None
    via: tuple[str, ...]

    @property
    def distance(self):
        if self.meters is None:
            return "—"
        return f"约 {round(self.meters)} 米" if self.meters else "站点附近"


class Circuit:
    """将经纬度投影到环线里程，顺、逆行方向由线路多边形的有向面积判断。"""

    def __init__(self, campus: str, key: str, name: str, line: list[Point], stops: list[Stop]):
        self.campus, self.key, self.name = campus, key, name
        self._zero = line[0]
        points = [self._xy(p) for p in line]
        if len(points) < 4 or self._distance(points[0], points[-1]) >= 30:
            raise ShuttleError("学校线路不是可识别的闭合环线，暂不能计算站距。")
        self.length = area = 0.0
        self._segments = []
        for (x, y), (u, v) in pairwise([*points, points[0]]):
            length = hypot(u - x, v - y)
            if length < 0.1:
                continue
            self._segments.append((x, y, u - x, v - y, length, self.length))
            self.length += length
            area += x * v - y * u
        if not 100 < self.length < 50000 or abs(area) <= 100:
            raise ShuttleError("学校线路形状异常，暂不能计算站距。")
        self.forward = CW if area < 0 else CCW
        self.stops = tuple(s.name for s in stops)
        self._locations = {s.name: self._xy(s) for s in stops}
        if len(self._locations) != len(stops):
            raise ShuttleError("线路中存在重名站点，暂不能确认方向。")
        self.offsets = {}
        for name, xy in self._locations.items():
            offset = self._snap(xy, 5)
            if offset is not None:
                self.offsets[name] = (offset,)
                continue
            # 真实线路有出入校门共用的路段。只有学校折线明确两次经过同一站点才保留双里程。
            visits = tuple(
                start for x, y, _, _, _, start in self._segments if self._distance((x, y), xy) < 1
            )
            if len(visits) == 2:
                self.offsets[name] = visits

    def _xy(self, point):
        return (
            (point.lng - self._zero.lng) * 111195 * cos(radians(self._zero.lat)),
            (point.lat - self._zero.lat) * 111195,
        )

    @staticmethod
    def _distance(a, b):
        return hypot(a[0] - b[0], a[1] - b[1])

    def _snap(self, xy, margin, bus=None):
        matches = []
        for x, y, dx, dy, length, start in self._segments:
            a, b = xy[0] - x, xy[1] - y
            t = min(1, max(0, (a * dx + b * dy) / length**2))
            matches.append(
                (hypot(a - t * dx, b - t * dy), start + t * length, dx / length, dy / length)
            )
        error, offset, *_ = min(matches)
        if error > 60:
            return None
        # 两段路紧挨着、沿路却相隔很远时，GPS 不足以判断在哪一侧。
        nearby = [m for m in matches if m[0] < error + margin]
        if bus and bus.bearing is not None and bus.moving is not False:
            angle = radians(bus.bearing)
            sign = 1 if bus.direction == self.forward else -1
            nearby = [m for m in nearby if sign * (m[2] * sin(angle) + m[3] * cos(angle)) > 0.65]
            if not nearby:
                return None
            _, offset, *_ = min(nearby)
        for _, along, *_ in nearby:
            gap = abs(along - offset)
            if min(gap, self.length - gap) > 120:
                return None
        return offset

    def _resolve(self, name):
        name = name.strip()
        choices = [n for n in self.stops if name in n or n == name.removesuffix("站")]
        if name not in self.stops:
            if len(choices) != 1:
                raise ShuttleError("请核对站名，可选 " + "、".join(choices or self.stops))
            name = choices[0]
        if name not in self.offsets:
            raise ShuttleError(f"{name}附近线路重叠或偏离，无法可靠计算站距。")
        return name

    def trip(self, origin="", destination="", direction=""):
        if direction and direction not in DIRECTIONS.values():
            raise ShuttleError("方向请选择顺时针或逆时针。")
        if destination and not origin:
            raise ShuttleError("请提供上车站。")
        start = self._resolve(origin) if origin else ""
        end = self._resolve(destination) if destination else ""
        if end:
            if end == start:
                raise ShuttleError("上车站和下车站相同，请重新选择。")
            if not direction:
                direction = min((CW, CCW), key=lambda d: self._leg(start, end, d)[0])
        return Trip(self.campus, self.key, start, end, direction)

    def _gap(self, start, end, direction):
        return ((end - start) if direction == self.forward else (start - end)) % self.length

    def _leg(self, origin, destination, direction):
        return min(
            (self._gap(a, b, direction), a)
            for a in self.offsets[origin]
            for b in self.offsets[destination]
        )

    def _ahead(self, offset, direction):
        return sorted(
            (self._gap(offset, value, direction), name)
            for name, visits in self.offsets.items()
            for value in visits
        )

    def ride(self, trip):
        if not trip.destination:
            return []
        meters, start = self._leg(trip.origin, trip.destination, trip.direction)
        return [name for gap, name in self._ahead(start, trip.direction) if 0 < gap <= meters]

    def locate(self, bus: Bus, trip: Trip) -> Arrival | None:
        if not bus.direction or (trip.direction and bus.direction != trip.direction):
            return None
        if bus.forward is not None and bus.forward != (bus.direction == self.forward):
            return None
        xy = self._xy(bus.position)
        offset = self._snap(xy, 8, bus)
        if offset is None:
            return None
        ahead = [(d, n) for d, n in self._ahead(offset, bus.direction) if d > 45]
        next_stop = ahead[0][1] if ahead else ""
        if not trip.origin:
            return Arrival(bus, next_stop, None, ())
        targets = self.offsets[trip.origin]
        if trip.destination:
            _, target = self._leg(trip.origin, trip.destination, trip.direction)
            targets = (target,)
        meters = min(self._gap(offset, target, bus.direction) for target in targets)
        if min(meters, self.length - meters) <= 45:
            if self._distance(xy, self._locations[trip.origin]) > 50:
                return None
            meters = 0
        return Arrival(bus, next_stop, meters, tuple(n for d, n in ahead if d < meters))


@dataclass(frozen=True)
class Snapshot:
    route: Circuit
    buses: tuple[Bus, ...]
    success_at: float | None
    fetched_at: float
    discarded: int = 0

    def healthy(self, now):
        return self.success_at is not None and -5 <= now - self.success_at <= 30

    def arrivals(self, trip: Trip, now: float):
        if (self.route.campus, self.route.key) != (trip.campus, trip.route_id):
            raise ShuttleError("线路已变更，请重新选择站点。")
        if not self.healthy(now):
            raise ShuttleError("学校数据源延迟或状态未知，暂停站距判断，稍后重试。")
        if self.route.trip(trip.origin, trip.destination, trip.direction) != trip:
            raise ShuttleError("站点已变更，请重新选择。")
        rows = [
            row
            for bus in self.buses
            if -5 <= now - bus.updated <= 30
            if (row := self.route.locate(bus, trip)) is not None
        ]
        return sorted(rows, key=lambda row: row.meters or 0)
