"""合成环线及公开接口响应。离线验证站距、提醒和 Agent 权限。"""

import json
from dataclasses import replace
from datetime import UTC, datetime

import pytest

from app.campus.szu.shuttle import ShuttleService, ShuttleWatch, register_shuttle_tools
from app.campus.szu.shuttle.route import Bus, CCW, CW, Circuit, Point, ShuttleError, Snapshot, Stop
from app.campus.szu.shuttle.service import HOME
from app.permissions import PermissionManager
from app.tool_registry import ToolRegistry


def xy(x, y):
    return {"lng": x / 111195, "lat": y / 111195}


def iso(value):
    return datetime.fromtimestamp(value, UTC).isoformat()


class Feed:
    def __init__(self):
        self.now = 1800000000.0
        self.urls = []
        self.entry = "/preview/v-1/"
        self.mock = False
        self.line = [xy(0, 0), xy(1000, 0), xy(1000, 1000), xy(0, 1000), xy(0, 0)]
        self.stops = [
            dict(id=str(i), name=n, campusId="yuehai", **self.line[i])
            for i, n in enumerate(("北门", "图书馆", "图书馆东", "西门"))
        ]
        self.bus = dict(
            id="abc",
            name="1号车",
            campusId="yuehai",
            routeId="campus:1",
            status="online",
            updatedAt=iso(self.now),
            position=xy(0, 250),
            directionAssignment=dict(direction="counterclockwise", effectiveDate="always"),
            motion=dict(
                moving=True, observedAt=iso(self.now), direction="counterclockwise", forward=True
            ),
        )
        self.health = dict(state="ok", stale=False, lastSuccessAt=iso(self.now))
        self.rows = [self.bus]
        self.service = ShuttleService(self.get, lambda: self.now)

    def get(self, url):
        self.urls.append(url)
        if url == HOME:
            return self.entry
        assert url.startswith(HOME + "preview/v-1/api/")
        path = url.split("/api/")[-1]
        data = {
            "campuses/yuehai/routes": [
                dict(
                    campusId="yuehai",
                    id="campus:1",
                    name="环线",
                    polyline=self.line,
                    stopIds=["0", "1", "2", "3"],
                )
            ],
            "routes/campus:1/stops": self.stops[::-1],
            "campuses/yuehai/vehicles": self.rows,
            "source-status": self.health,
        }
        return {"data": data[path], "mock": self.mock}


@pytest.fixture
def feed():
    return Feed()


def test_public_feed_refreshes_vehicles_but_only_caches_routes(feed):
    first = feed.service.snapshot("yuehai")
    route = first.route
    assert route.stops == ("北门", "图书馆", "图书馆东", "西门")
    trip = route.trip("北门站", "图书馆")
    assert trip.direction == CCW and route.ride(trip) == ["图书馆"]
    assert route.trip("图书馆", "北门").direction == CW
    assert route.ride(route.trip("北门", "图书馆", CW)) == ["西门", "图书馆东", "图书馆"]
    row = first.arrivals(trip, feed.now)[0]
    assert row.meters == pytest.approx(250)
    assert row.next_stop == "北门" and not row.via
    feed.bus["position"] = xy(100, 0)
    second = feed.service.snapshot("yuehai")
    assert second.route is route
    assert second.arrivals(trip, feed.now)[0].meters == pytest.approx(3900)
    assert not second.arrivals(route.trip("北门", direction=CW), feed.now)
    assert len(feed.urls) == 7
    feed.now += 901
    assert feed.service.route("yuehai") is not route
    with pytest.raises(ShuttleError, match="图书馆、图书馆东"):
        route.trip("图书")
    with pytest.raises(ShuttleError):
        route.trip("北门", "北门")


@pytest.mark.parametrize(
    "entry",
    [
        "https://other.example/preview/a/",
        "//fake.example/preview/a/",
        "/preview/test/?token=1",
        "http://kpeak.szu.edu.cn:8443/preview/x/",
    ],
)
def test_home_redirect_must_be_school_preview(feed, entry):
    feed.entry = entry
    with pytest.raises(ShuttleError):
        feed.service.route("yuehai")
    assert feed.urls == [HOME]


@pytest.mark.parametrize("bad", ["mock", "wrong_campus", "duplicate", "missing_stop", "open_line"])
def test_feed_rejects_invalid_snapshot_and_rediscovers_entry(feed, bad):
    if bad == "mock":
        feed.mock = True
    elif bad == "wrong_campus":
        feed.bus["campusId"] = "lihu"
    elif bad == "duplicate":
        feed.rows.append(feed.bus)
    elif bad == "missing_stop":
        feed.stops.pop()
    else:
        feed.line.pop()
    for _ in range(2):
        with pytest.raises(ShuttleError):
            feed.service.snapshot("yuehai")
    assert feed.urls.count(HOME) == 2


@pytest.mark.parametrize(
    "issue", ["future", "stale", "offline", "conflict", "off_route", "unknown", "forward"]
)
def test_unreliable_fixes_never_notify(feed, issue):
    if issue in ("stale", "future"):
        feed.bus["updatedAt"] = iso(feed.now + (-31 if issue == "stale" else 6))
    elif issue == "offline":
        feed.bus["status"] = "offline"
    elif issue == "conflict":
        feed.bus["motion"]["direction"] = "clockwise"
    elif issue == "off_route":
        feed.bus["position"] = xy(500, 500)
    elif issue == "unknown":
        feed.bus.pop("directionAssignment")
        feed.bus.pop("motion")
    elif issue == "forward":
        feed.bus["motion"]["forward"] = False
    snapshot = feed.service.snapshot("yuehai")
    assert not snapshot.arrivals(snapshot.route.trip("北门"), feed.now)


def test_conflicting_motion_needs_real_displacement_before_notifying(feed):
    feed.bus["speed"] = 20
    feed.bus["motion"]["moving"] = False
    watch = ShuttleWatch(feed.service.clock)
    booking = watch.change(None, feed.service.route("yuehai").trip("北门"))
    for distance in (250, 245):
        feed.now += 6
        feed.bus.update(position=xy(0, distance), updatedAt=iso(feed.now))
        assert not watch.accept(booking, feed.service.snapshot("yuehai"))
    feed.now += 6
    feed.bus.update(position=xy(0, 215), updatedAt=iso(feed.now))
    assert "215 米" in watch.accept(booking, feed.service.snapshot("yuehai"))


def test_retraced_road_requires_motion_and_uses_the_correct_visit():
    line = [
        Point(**xy(*p))
        for p in [(-400, 0), (0, 0), (900, 0), (900, 900), (0, 900), (0, 0), (-400, 0)]
    ]
    stops = [
        Stop(id=str(i), name=n, campusId="lihu", **line[i].model_dump())
        for i, n in enumerate(["校门", "路口", "操场", "图书馆"])
    ]
    route = Circuit("lihu", "l", "环线", line, stops)
    assert len(route.offsets["路口"]) == 2
    bus = Bus("test", "1号", Point(**xy(-150, 0)), 200, CCW, True)
    toward = route.trip("路口", "操场")
    assert route.locate(bus, toward) is None
    assert route.locate(replace(bus, bearing=90), toward).meters == pytest.approx(150)
    assert route.locate(replace(bus, bearing=270), toward).meters > 500
    assert route.locate(replace(bus, bearing=270), route.trip("校门")).meters == pytest.approx(250)


def test_watch_freshness_movement_expiry_and_delayed_response(feed):
    snapshot = feed.service.snapshot("yuehai")
    trip = snapshot.route.trip("北门")
    watch = ShuttleWatch(feed.service.clock)
    booking = watch.change(None, trip)
    assert not watch.accept(
        booking, replace(snapshot, buses=(replace(snapshot.buses[0], moving=False),))
    )
    assert not watch.accept(booking, snapshot)
    for bad in [None, feed.now - 31, feed.now + 9]:
        with pytest.raises(ShuttleError):
            watch.accept(booking, replace(snapshot, success_at=bad))
    watch.change(booking)
    newer = watch.change(None, trip)
    assert not watch.accept(booking, snapshot)
    with pytest.raises(ShuttleError):
        watch.change(booking)
    assert "北门" in watch.accept(newer, snapshot)
    assert watch.active is None
    assert not watch.accept(newer, snapshot)
    current = watch.change(None, trip)
    feed.now += 1800
    assert not watch.accept(current, snapshot)
    assert watch.expire()
    assert watch.active is None


def test_entering_station_requires_a_previous_approach_and_rejects_jumps(feed):
    snapshot = feed.service.snapshot("yuehai")
    watch = ShuttleWatch(feed.service.clock)
    booking = watch.change(None, snapshot.route.trip("北门"), 0)

    def poll(meters, moving=True):
        feed.now += 6
        bus = replace(
            snapshot.buses[0], position=Point(**xy(0, meters)), moving=moving, updated=feed.now
        )
        return watch.accept(booking, Snapshot(snapshot.route, (bus,), feed.now, feed.now))

    assert not poll(0, False)
    assert not poll(500)
    assert not poll(5)
    assert not poll(65)
    assert "已到北门附近" in poll(20, False)
    assert not poll(0)


def test_agent_tools_share_exactly_one_booking_and_one_approval(feed):
    prompts = []
    tools = ToolRegistry(PermissionManager(lambda m: prompts.append(m) or True))
    watch = ShuttleWatch(feed.service.clock)
    register_shuttle_tools(tools, feed.service, watch)
    args = json.dumps({"campus": "粤海校区", "origin": "北门", "destination": "图书馆"})
    assert "图书馆" in tools.execute("get_shuttle_routes", '{"campus":"粤海"}').content
    result = tools.execute("get_shuttle_location", args)
    assert "250 米" in result.content and not prompts
    assert "abc" not in result.content and "preview" not in result.content
    assert tools.execute("watch_shuttle", args).status == "watching"
    assert tools.execute("watch_shuttle", args).status == "already_active"
    assert len(prompts) == 1 and "北门 → 图书馆" in prompts[0]
    assert tools.execute("stop_shuttle_watch", "{}").status == "stopped"
    assert len(prompts) == 2 and watch.active is None
    assert all("北门" not in url for url in feed.urls)


def test_read_only_runtime_and_refusal(feed):
    tools = ToolRegistry()
    register_shuttle_tools(tools, feed.service, None)
    assert not tools.is_available("watch_shuttle")
    prompts = []
    watch = ShuttleWatch(feed.service.clock)
    tools = ToolRegistry(PermissionManager(lambda m: prompts.append(m) or False))
    register_shuttle_tools(tools, feed.service, watch)
    assert tools.execute("watch_shuttle", '{"campus":"粤海","origin":"图书"}').is_error
    assert not prompts
    for _ in range(2):
        assert (
            tools.execute("watch_shuttle", '{"campus":"粤海","origin":"北门"}').status
            == "cancelled"
        )
    assert len(prompts) == 1 and watch.active is None
    feed.health["stale"] = True
    assert tools.execute("get_shuttle_location", '{"campus":"粤海"}').is_error
