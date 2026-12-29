"""提供公开实时查询及桌面预约能力，工具选择和追问交给 Agent Loop。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.tools.registry import Tool, ToolRegistry
from app.runtime.events import ShuttlePreview
from app.tools.result import ToolResult
from app.runtime.working_memory import ShuttleFocus, WorkingMemory

from .route import CAMPUSES, ShuttleError
from .service import CHINA, ShuttleService
from .watch import ShuttleWatch


class Empty(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Campus(Empty):
    campus: Literal["粤海", "丽湖"]

    @field_validator("campus", mode="before")
    @classmethod
    def normalize(cls, value):
        if isinstance(value, str):
            return CAMPUSES.get(value, value.strip().removesuffix("校区"))
        return value

    @property
    def key(self):
        return next(k for k, v in CAMPUSES.items() if v == self.campus)


class Query(Campus):
    origin: str = Field(default="", max_length=64, description="上车站，省略时查看全校区车辆")
    destination: str = Field(default="", max_length=64, description="下车站，给出后默认走较短方向")
    direction: Literal["顺时针", "逆时针", ""] = ""

    def trip(self, route):
        return route.trip(self.origin, self.destination, self.direction)


class Location(Query):
    campus: Literal["粤海", "丽湖"] | None = None
    previous: bool = Field(
        default=False, description="沿用本会话上次查询路线，刷新实时定位，省略未改的字段"
    )


class WatchUpdate(Empty):
    meters: int | None = Field(
        default=None, ge=0, le=1200, strict=True, description="绝对提醒距离，0 或 50 至 1200 米"
    )
    factor: float | None = Field(
        default=None, gt=0, le=24, strict=True, description="相对于当前距离的倍数，与 meters 二选一"
    )
    origin: str | None = Field(default=None, min_length=1, max_length=64)
    destination: str | None = Field(
        default=None, max_length=64, description="只在用户改下车站时填，空串清除"
    )
    direction: Literal["顺时针", "逆时针", ""] | None = None


class WatchQuery(Query):
    origin: str = Field(min_length=1, max_length=64, description="要等车的上车站")
    meters: int = Field(
        default=600,
        ge=0,
        le=1200,
        strict=True,
        description="提前 50 至 1200 米，0 表示进站附近再提醒",
    )


def register_shuttle_tools(
    tools: ToolRegistry,
    service: ShuttleService,
    watch: ShuttleWatch | None,
    *,
    working: WorkingMemory | None = None,
):
    def register(name, description, model, handler, *, reusable=False, changes_state=False):
        def run(args):
            try:
                return handler(args)
            except ShuttleError as exc:
                return {"error": str(exc)}

        tools.register(
            Tool(name, description, model, run, reusable=reusable, changes_state=changes_state)
        )

    def routes(args):
        route = service.route(args.key)
        if working is not None:
            working.touched.add("shuttle")
        return {"route": route.name, "stops": route.stops, "order": route.forward}

    def location(args: Location):
        if args.previous:
            last = working.topics.shuttle if working else None
            if not last or (args.campus and args.campus != last.campus):
                return {
                    "status": "reference_unavailable",
                    "message": "没有该校区的上次路线，请指定上车站。",
                }
            changes = args.model_dump(exclude_unset=True, exclude_none=True, exclude={"previous"})
            args = Query(**{**last.model_dump(), **changes})
        if not args.campus:
            raise ShuttleError("请传校区或用 previous=true 刷新上次路线。")
        snapshot = service.snapshot(args.key)
        route = snapshot.route
        trip = args.trip(route)
        rows = snapshot.arrivals(trip, service.clock())
        ride_stops = route.ride(trip)
        if working is not None:
            working.topics.shuttle = ShuttleFocus(
                campus=args.campus,
                origin=trip.origin,
                destination=trip.destination,
                direction=trip.direction,
            )
            working.touched.add("shuttle")
        payload = {
            "campus": args.campus,
            "checked_at": datetime.fromtimestamp(snapshot.fetched_at, CHINA).isoformat(
                timespec="seconds"
            ),
            "origin": trip.origin,
            "direction": trip.direction or "双向",
            "destination": trip.destination or None,
            "next_after_boarding": ride_stops[0] if ride_stops else None,
            "ride_stops": ride_stops,
            "vehicles": [
                {
                    "name": row.bus.name,
                    "direction": row.bus.direction,
                    "next_stop": row.next_stop,
                    "to_origin": row.distance,
                    "via": row.via,
                    "moving": row.bus.moving,
                    "gps_time": datetime.fromtimestamp(row.bus.updated, CHINA).strftime("%H:%M:%S"),
                }
                for row in rows
            ],
            "note": (
                "车辆即将到达的站看各车 next_stop。next_after_boarding 和 ride_stops 只描述从上车站出发后的行程。"
                "指代有歧义可以同时说明两个参照点。站距沿线路计算，无可靠到站分钟数。仅列定位有效的匹配车辆，空列表不能证明停运。"
            ),
        }

        preview = ShuttlePreview(
            args.key,
            trip.origin or "",
            trip.destination or "",
            trip.direction or "",
            datetime.fromtimestamp(snapshot.fetched_at, CHINA).strftime("%H:%M:%S"),
            tuple((r.bus.name, r.next_stop, r.distance) for r in rows[:3]),
        )
        return ToolResult.from_payload(payload, preview=preview, item_count=len(rows))

    register(
        "get_shuttle_routes", "查询深圳大学荔园小巴环线与官方站名。", Campus, routes, reusable=True
    )
    register(
        "get_shuttle_location",
        "实时查询深大荔园小巴位置、下一站及距上车站多远。只给上车站可查双向。",
        Location,
        location,
    )
    if watch is None:
        return

    def active():
        booking = watch.active
        return booking if booking and booking.expires > watch.clock() else None

    def status(_):
        current = active()
        if working is not None:
            working.touched.add("shuttle")
        if not current:
            return {"status": "inactive"}
        trip = current.trip
        return {
            "status": "active",
            "campus": CAMPUSES[trip.campus],
            "origin": trip.origin,
            "destination": trip.destination,
            "direction": trip.direction or "双向",
            "meters": current.meters,
            "expires_at": datetime.fromtimestamp(current.expires, CHINA).isoformat(
                timespec="seconds"
            ),
        }

    def receipt(code, text):
        # Agent 直接展示真实回执，独立复用工具时仍提供结构化结果。
        if working is not None:
            working.touched.add("shuttle")
            if code == "inactive":
                return {"status": code, "message": text}
            return ToolResult.local(text, status=code, committed=code in ("watching", "stopped"))
        return {"status": code, "message": text}

    def apply(current, trip, meters, *, keep_expiry=False):
        if meters != 0 and not 50 <= meters <= 1200:
            raise ShuttleError("提醒距离应为 50 至 1200 米，到站附近提醒请用 0。")
        if current and current.trip == trip and current.meters == meters:
            return receipt("already_active", f"小巴提醒已生效，无需重复设置。{current.description}")
        when = f"距上车站约 {meters} 米时" if meters else "到上车站附近时"
        duration = "保留原有效期" if current and keep_expiry else "最多等 30 分钟"
        prompt = f"开启荔园小巴提醒\n{trip.title}\n{when}提醒一次，{duration}。"
        if current:
            prompt += f"\n将替换当前提醒「{current.description}」。"
        if not tools.permissions.approve("shuttle.write", prompt):
            return receipt("cancelled", "已取消本次设置，未开启新提醒。")
        saved = watch.change(current, trip, meters, keep_expiry=keep_expiry)
        until = datetime.fromtimestamp(saved.expires, CHINA).strftime("%H:%M")
        action = "更新" if current else "开启"
        return receipt(
            "watching",
            f"已{action}小巴到站提醒。{saved.description}。"
            f"有效至 {until}，请保持桌面应用运行和电脑唤醒。",
        )

    def start(args):
        watch.expire()
        current = active()
        route = service.route(args.key)
        trip = args.trip(route)
        if current and current.trip.campus == trip.campus and current.trip.origin == trip.origin:
            # 兼容旧模型对同一预约重发创建请求。未指定的线路字段保持不变。
            fields = args.model_fields_set
            if "destination" not in fields:
                trip = route.trip(
                    trip.origin,
                    current.trip.destination,
                    args.direction if "direction" in fields else current.trip.direction,
                )
        return apply(current, trip, args.meters, keep_expiry=bool(current and current.trip == trip))

    def update(args: WatchUpdate):
        current = active()
        if not current:
            return receipt("inactive", "当前没有生效的小巴提醒，未修改。")
        if args.meters is not None and args.factor is not None:
            raise ShuttleError("请选择绝对距离或相对倍数其中一种。")
        trip = current.trip
        if any(x is not None for x in (args.origin, args.destination, args.direction)):
            trip = service.route(trip.campus).trip(
                args.origin or trip.origin,
                args.destination if args.destination is not None else trip.destination,
                args.direction if args.direction is not None else trip.direction,
            )
        meters = current.meters if args.meters is None else args.meters
        if args.factor is not None:
            meters = round(current.meters * args.factor)
            if meters == 0:
                raise ShuttleError("无法按比例调整到站附近提醒，请指定有效的米数。")
        return apply(current, trip, meters, keep_expiry=True)

    def stop(_):
        current = active()
        if not current:
            return receipt("inactive", "当前没有生效的小巴到站提醒。")
        if not tools.permissions.approve(
            "shuttle.write", f"取消荔园小巴提醒\n{current.description}", operation="shuttle.cancel"
        ):
            return receipt("cancelled", "已放弃本次操作，未取消原提醒。")
        watch.change(current)
        return receipt("stopped", f"已取消小巴到站提醒。{current.description}。")

    register(
        "get_shuttle_watch", "读取当前生效的提醒、线路和距离。与最近查询过的车无关。", Empty, status
    )
    register(
        "update_shuttle_watch",
        "修改当前提醒，仅传用户明确改动的字段，其他自动保留。按比例改距离用 factor。",
        WatchUpdate,
        update,
        changes_state=True,
    )
    register(
        "watch_shuttle",
        "仅用户明确要求新建或换乘另一条路线时开启提醒。修改原提醒用 update_shuttle_watch。系统统一确认。",
        WatchQuery,
        start,
        changes_state=True,
    )
    register(
        "stop_shuttle_watch",
        "取消正在等待的荔园小巴到站提醒，系统会确认。",
        Empty,
        stop,
        changes_state=True,
    )
