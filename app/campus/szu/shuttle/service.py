"""深大公开小巴接口。不带用户登录态，不发送用户站点。"""

import json
import re
from datetime import datetime, timedelta, timezone
from http.client import HTTPException
from threading import RLock
from time import time
from urllib.error import HTTPError
from urllib.parse import urljoin
from urllib.request import HTTPRedirectHandler, Request, build_opener

from pydantic import BaseModel, ConfigDict, Field

from .route import CAMPUSES, DIRECTIONS, Bus, Circuit, Point, ShuttleError, Snapshot, Stop

HOME = "https://kpeak.szu.edu.cn:8443/"
CHINA = timezone(timedelta(hours=8))


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _get(url):
    request = Request(url, headers={"Cache-Control": "no-cache"})
    try:
        with build_opener(_NoRedirect).open(request, timeout=5) as response:
            if response.status == 200 and url != HOME:
                body = response.read(2_000_000)
                if len(body) < 2_000_000:
                    return json.loads(body)
    except HTTPError as exc:
        with exc:
            if url == HOME and exc.code in (301, 302, 303, 307, 308):
                return exc.headers.get("Location", "")
    raise ShuttleError("小巴服务入口暂不可用，请稍后刷新。")


def _stamp(value):
    if isinstance(value, str):
        try:
            stamp = datetime.fromisoformat(value)
            if stamp.tzinfo is not None:
                return stamp.timestamp()
        except (ValueError, OverflowError):
            pass
    return None


class _Line(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str = Field(pattern=r"^[A-Za-z0-9:_-]+$")
    campusId: str
    name: str = Field(min_length=1, max_length=80)
    polyline: list[Point] = Field(min_length=4, max_length=5000)
    stopIds: list[str] = Field(min_length=2, max_length=200)


def _vehicle(row, route, now):
    if row.get("campusId") != route.campus or row.get("routeId") != route.key:
        raise ShuttleError("车辆与当前校区或线路不符，等待更新。")
    updated = _stamp(row.get("updatedAt"))
    if row.get("status") != "online" or updated is None or not -5 <= now - updated <= 30:
        return None
    if not all(isinstance(row.get(key), str) and 0 < len(row[key]) <= 64 for key in ("id", "name")):
        return None
    today = datetime.fromtimestamp(now, CHINA).date().isoformat()
    stable, daily, motion = (
        row.get(key) or {} for key in ("stableDirection", "directionAssignment", "motion")
    )
    direction = moving = forward = bearing = None
    confirmed = _stamp(stable.get("confirmedAt"))
    if (
        stable.get("routeId") == route.key
        and stable.get("effectiveDate") == today
        and confirmed is not None
        and confirmed <= now + 5
    ):
        direction = DIRECTIONS.get(stable.get("direction"))
    if (
        not direction
        and daily.get("routeId") in (None, route.key)
        and daily.get("effectiveDate") in (today, "always")
    ):
        direction = DIRECTIONS.get(daily.get("direction"))
    seen = _stamp(motion.get("observedAt"))
    speed = row.get("speed")
    has_speed = isinstance(speed, (int, float)) and 5 <= speed <= 60
    if (
        seen is not None
        and -5 <= now - seen <= 30
        and -5 <= updated - seen <= 30
        and motion.get("routeId") in (None, route.key)
    ):
        measured = DIRECTIONS.get(motion.get("direction"))
        moving = motion.get("moving") if isinstance(motion.get("moving"), bool) else None
        # 接口偶尔同时返回非零车速和 moving=false。仅凭车速不触发，等两次定位核对。
        if moving is False and has_speed:
            moving = None
        # 当日分配与最新移动方向冲突时，等下一次确认。
        if measured and direction and measured != direction and moving is not False:
            direction = None
        else:
            direction = direction or measured
            if measured == direction and isinstance(motion.get("forward"), bool):
                forward = motion["forward"]
            angle = motion.get("bearing")
            if moving and isinstance(angle, (float, int)) and 0 <= angle < 360:
                bearing = angle
    heading = row.get("heading")
    if (
        bearing is None
        and has_speed
        and row.get("headingKnown") is True
        and isinstance(heading, (float, int))
        and 0 <= heading < 360
    ):
        bearing = heading
    return Bus(
        row["id"],
        row["name"],
        Point.model_validate(row["position"]),
        updated,
        direction,
        moving,
        forward,
        bearing,
    )


class ShuttleService:
    """网络访问仅在工作线程中串行执行。只缓存线路，车辆和健康状态每次重新读取。"""

    def __init__(self, get=_get, clock=time):
        self._get, self.clock = get, clock
        self._base = None
        self._routes = {}
        self._lock = RLock()

    def _read(self, path):
        if not self._base:
            target = urljoin(HOME, self._get(HOME))
            if not re.fullmatch(re.escape(HOME) + r"preview/[A-Za-z0-9_-]+/?", target):
                raise ShuttleError("小巴服务入口不符合学校公开地址。")
            self._base = target.rstrip("/") + "/api/"
        payload = self._get(self._base + path)
        if payload.get("mock") is not False:
            raise ShuttleError("学校未返回真实小巴数据，已跳过本次刷新。")
        return payload["data"]

    def _load_route(self, campus):
        cached = self._routes.get(campus)
        if cached and 0 <= self.clock() - cached[0] < 900:
            return cached[1]
        rows = self._read(f"campuses/{campus}/routes")
        if not isinstance(rows, list) or len(rows) != 1:
            raise ShuttleError("校区环线发生变化，暂时无法确认路线。")
        line = _Line.model_validate(rows[0])
        if line.campusId != campus or len(set(line.stopIds)) != len(line.stopIds):
            raise ShuttleError("环线校区或站点不匹配。")
        items = self._read(f"routes/{line.id}/stops")
        stops = {
            stop.id: stop for row in items if (stop := Stop.model_validate(row)).campusId == campus
        }
        if len(items) != len(stops) or not set(line.stopIds).issubset(stops):
            raise ShuttleError("学校站点列表不完整或校区不符。")
        route = Circuit(
            campus, line.id, line.name, line.polyline, [stops[key] for key in line.stopIds]
        )
        self._routes[campus] = self.clock(), route
        return route

    def _fetch(self, campus, live):
        if campus not in CAMPUSES:
            raise ShuttleError("请选择粤海或丽湖校区。")
        with self._lock:
            try:
                route = self._load_route(campus)
                if not live:
                    return route
                rows = self._read(f"campuses/{campus}/vehicles")
                health = self._read("source-status")
                success = None
                if health.get("state") == "ok" and health.get("stale") is False:
                    success = _stamp(health.get("lastSuccessAt"))
                now = self.clock()
                if not isinstance(rows, list) or len(rows) > 500:
                    raise ShuttleError("小巴车辆列表异常。")
                buses = tuple(bus for row in rows if (bus := _vehicle(row, route, now)))
                if len({bus.id for bus in buses}) != len(buses):
                    raise ShuttleError("车辆定位重复，等待下一次更新。")
                return Snapshot(route, buses, success, now, len(rows) - len(buses))
            except (
                ShuttleError,
                ValueError,
                KeyError,
                AttributeError,
                TypeError,
                OSError,
                HTTPException,
                RecursionError,
            ) as exc:
                self._base = None
                self._routes.clear()
                if isinstance(exc, ShuttleError):
                    raise
                if isinstance(exc, (OSError, HTTPException)):
                    raise ShuttleError("暂时无法连接深大小巴服务，请稍后重试。") from None
                raise ShuttleError("学校小巴数据格式异常，无法核对。") from None

    def route(self, campus: str) -> Circuit:
        return self._fetch(campus, False)

    def snapshot(self, campus: str) -> Snapshot:
        return self._fetch(campus, True)
