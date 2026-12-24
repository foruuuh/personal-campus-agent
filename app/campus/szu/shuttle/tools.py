"""提供公开实时查询及桌面预约能力，工具选择和追问交给 Agent Loop。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.tool_registry import Tool, ToolRegistry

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
    tools: ToolRegistry, service: ShuttleService, watch: ShuttleWatch | None
):
    def register(name, description, model, handler, *, reusable=False):
        def run(args):
            try:
                return handler(args)
            except ShuttleError as exc:
                return {"error": str(exc)}

        tools.register(Tool(name, description, model, run, reusable=reusable))

    def routes(args):
        route = service.route(args.key)
        return {"route": route.name, "stops": route.stops, "order": route.forward}

    def location(args):
        snapshot = service.snapshot(args.key)
        route = snapshot.route
        trip = args.trip(route)
        rows = snapshot.arrivals(trip, service.clock())
        return {
            "campus": args.campus,
            "checked_at": datetime.fromtimestamp(snapshot.fetched_at, CHINA).isoformat(
                timespec="seconds"
            ),
            "origin": trip.origin,
            "direction": trip.direction or "双向",
            "ride_stops": route.ride(trip),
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
            "note": "仅列出定位新鲜、方向和位置可核实的匹配车辆。站距沿线路计算，无可靠到站分钟数。空列表不能证明停运。",
        }

    register(
        "get_shuttle_routes", "查询深圳大学荔园小巴环线与官方站名。", Campus, routes, reusable=True
    )
    register(
        "get_shuttle_location",
        "实时查询深大荔园小巴位置、下一站及距上车站多远。只给上车站可查双向。",
        Query,
        location,
    )
    if watch is None:
        return

    def start(args):
        if 0 < args.meters < 50:
            raise ShuttleError("提前距离最少 50 米，到站附近提醒请用 0。")
        trip = args.trip(service.route(args.key))
        current = watch.active
        if current and current.trip == trip and current.meters == args.meters:
            return {"status": "already_active", "message": current.description}
        when = f"距上车站约 {args.meters} 米时" if args.meters else "到上车站附近时"
        prompt = f"开启荔园小巴提醒\n{trip.title}\n{when}提醒一次，最多等 30 分钟。"
        if current:
            prompt += f"\n将替换当前提醒「{current.description}」。"
        if not tools.permissions.approve("shuttle.write", prompt):
            return {"status": "cancelled", "message": "未开启新提醒。"}
        active = watch.change(current, trip, args.meters)
        return {
            "status": "watching",
            "message": active.description,
            "expires_at": datetime.fromtimestamp(active.expires, CHINA).strftime("%H:%M"),
            "note": "保持桌面应用运行、电脑唤醒。定位异常时暂停判断。",
        }

    def stop(_):
        current = watch.active
        if not current:
            return {"status": "inactive"}
        if not tools.permissions.approve(
            "shuttle.write", f"取消荔园小巴提醒\n{current.description}"
        ):
            return {"status": "cancelled", "message": "未取消原提醒。"}
        watch.change(current)
        return {"status": "stopped"}

    register(
        "watch_shuttle",
        "用户希望等车提醒时，创建或替换桌面一次性提醒。系统会统一确认，无需预先询问。",
        WatchQuery,
        start,
    )
    register("stop_shuttle_watch", "取消正在等待的荔园小巴到站提醒，系统会确认。", Empty, stop)
