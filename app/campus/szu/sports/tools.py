"""体育场馆查询工具。仅提供本次校方查询的字段，不暴露认证凭据和原始响应。"""

import json
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from pydantic import BaseModel, ConfigDict, Field

from app.runtime.events import Kind, SlotPreview, SportsPreview
from app.tools.registry import Tool
from app.tools.result import ToolResult

from .evidence import VenueFinding
from .models import CHINA, Schedule, SportsError, SportsQuery, VenueSearch, clocks


@dataclass(frozen=True, slots=True)
class SportsEvidence:
    """仅供本轮复核失败时展示。只从校方结构化字段或可公开的业务异常构造。"""

    summary: str
    day: date | None = None


def _failure(error: SportsError, *, stage: str, proposal=False):
    payload = {"error": str(error)}
    if proposal:
        payload["confirmation"] = "未生成确认卡，未提交。"
    evidence = SportsEvidence(f"{stage}失败。{error}")
    return ToolResult.from_payload(
        payload,
        details=evidence,
    )


class Request(VenueSearch):
    position: int | None = Field(
        None,
        ge=1,
        strict=True,
        description="从 1 起，按本会话上次场馆卡片顺序复用第几项的筛选条件，重新查询。",
    )
    previous: bool = Field(
        False,
        description="沿用上次单项条件，只填改动项。显式 null 清空，涉及多项时指定校区、项目和日期。",
    )


def visible(result: Schedule):
    query = result.query
    choices = [a for a in result.catalog if a.matches(query)] or result.catalog
    data = {
        "checked_at": result.checked_at.isoformat(timespec="seconds"),
        "filters": query.model_dump(exclude_defaults=True, mode="json"),
        "availability_status": result.availability,
        "open_dates": [d.isoformat() for d in result.dates],
        "catalog_size": len(result.catalog),
        "options": [
            {"campus": a.campus, "sport": a.sport, "mode": a.mode, "venues": a.names}
            for a in choices
        ],
    }
    if result.message:
        data["note"] = result.report
    if not result.slots:
        data["meaning"] = (
            "仅目录和开放日。核实有空场的场馆可按校区、项目和日期继续查 first_available，指定时间用 time_range。"
        )
    else:
        slots = result.scoped_slots
        data["times"] = [
            {"time": s.time, "elapsed": True, "status": s.state}
            if s.elapsed
            else {"time": s.time, "selectable": s.enabled}
            for s in slots
        ]
        data["availability"] = []
        for slot in slots:
            if slot.elapsed:
                if query.time_range:
                    data["availability"].append(
                        {"time": slot.time, "elapsed": True, "status": f"{slot.state}，未查询余量"}
                    )
                continue
            if slot.courts is None:
                continue
            venues = {}
            for court in slot.courts:
                group = venues.setdefault(
                    court.venue, {"available": [], "unavailable": 0, "unknown": 0}
                )
                if court.available:
                    group["available"].append(court.name)
                    group.setdefault("prices", {})[court.name] = court.price or "校方未报价"
                else:
                    group["unknown" if court.available is None else "unavailable"] += 1
            for group in venues.values():
                group["available_count"] = len(group["available"])
            row = {
                "time": slot.time,
                "venues": venues,
                "available_count": sum(g["available_count"] for g in venues.values())
                if venues
                else None,
                "returned": len(slot.courts),
            }
            if quote := slot.quote:
                row["quote"] = quote
            if not venues:
                row["status"] = "未返回数据，余量未知"
            elif all(c.available is False for c in slot.courts):
                row["status"] = "不可用，校方未提供原因"
            elif any(c.available is None for c in slot.courts):
                row["status"] = "含状态未知的场地，仅统计已确认可用数"
            data["availability"].append(row)
        data["meaning"] = (
            "elapsed 时段已开始或已结束，未查余量。数量和报价仅含确认可用场地。不可用原因未知，未报价不代表免费。"
            if data["availability"]
            else "仅有时段表。需要空场时按当前项目继续查 first_available 或 time_range。"
        )
    if result.availability == "unavailable":
        data["meaning"] = "暂无可预约仅限本次筛选和查询时刻，原因见 note。"
    elif result.availability == "unknown":
        data["meaning"] = "校方信息不足，无法判断本次筛选是否有空场。"
    elif result.availability == "available" and getattr(query, "first_available", False):
        data["meaning"] = (
            "查到各馆有可用场地即停。仅报告已查到的时段，不能排除其他空场。需要完整余量时带 time_range 并关闭 first_available。"
        )
    return data


def _slot_summary(data: dict, common: dict) -> dict:
    """预算最紧时只列每场的核实状态。按报价分组，不跨空档拼成连续时段。"""
    rows = {row["time"]: row for row in data["availability"] if not row.get("elapsed")}
    summary = dict(common)
    for slot in data["times"]:
        when = slot["time"]
        row = rows.get(when)
        if slot.get("elapsed"):
            state = "ended" if slot["status"] == "已结束" else "elapsed"
        elif slot["selectable"] is not True:
            state = "disabled" if slot["selectable"] is False else "unknown"
        elif row is None:
            state = "selectable_unchecked"
        elif row["available_count"]:
            prices = {
                price
                for venue in row["venues"].values()
                for price in venue.get("prices", {}).values()
            }
            quote = "、".join(sorted(prices)) or row.get("quote", "校方未报价")
            summary.setdefault("available_by_quote", {}).setdefault(quote, []).append(when)
            if not any(v["unknown"] for v in row["venues"].values()):
                continue
            state = "some_courts_unknown"
        elif not row["returned"] or any(v["unknown"] for v in row["venues"].values()):
            state = "unknown"
        else:
            state = "unavailable"
        summary.setdefault(state, []).append(when)
    return summary


def compact_views(data: dict, *, include_summary: bool = False) -> tuple[dict, ...]:
    """只从已公开字段生成替代表示。不从“可选”推断“有空场”。"""
    terminal = data.get("availability_status") in ("unavailable", "unknown")
    common = {
        key: data[key]
        for key in ("checked_at", "filters", "note", "availability_status")
        if key in data
    }
    if not data.get("times"):
        if terminal:
            return ({**common, "open_dates": data["open_dates"], "meaning": data["meaning"]},)
        # 目录查询本身没有场地余量，保留可继续查询的校区、项目和预约方式。
        catalog = {k: v for k, v in data.items() if k != "options"}
        projects = {}
        for option in data["options"]:
            modes = projects.setdefault(option["campus"], {})
            sports = modes.setdefault(option["mode"], {})
            sports.setdefault(option["sport"], []).extend(option["venues"])
        return (
            {**catalog, "venues_by_campus_mode_sport": projects},
            {
                **catalog,
                "projects_by_campus_and_mode": {
                    campus: {mode: list(sports) for mode, sports in modes.items()}
                    for campus, modes in projects.items()
                },
                "meaning": "仅项目目录，未核实余量。",
            },
        )

    times = {"selectable": [], "disabled": [], "unknown": []}
    states = {True: "selectable", False: "disabled", None: "unknown"}
    for slot in data["times"]:
        if slot.get("elapsed"):
            key = "ended" if slot.get("status") == "已结束" else "elapsed"
            times.setdefault(key, []).append(slot["time"])
        else:
            times[states[slot["selectable"]]].append(slot["time"])

    # 同一批场地往往跨多个时段可用。只合并明细完全相同的行，保留非连续时段。
    groups = {}
    by_venue = {}
    totals = {}
    empty = []
    quotes = {}
    for slot in data["availability"]:
        if slot.get("elapsed"):
            continue
        if quote := slot.get("quote"):
            quotes.setdefault(quote, []).append(slot["time"])
        details = {k: v for k, v in slot.items() if k != "time"}
        key = json.dumps(details, ensure_ascii=False, sort_keys=True)
        groups.setdefault(key, {"times": [], **details})["times"].append(slot["time"])
        if not slot["returned"]:
            empty.append(slot["time"])
            continue
        counts = [slot["available_count"], 0, 0]
        for venue, row in slot["venues"].items():
            by_venue.setdefault(venue, {})[slot["time"]] = [
                row["available_count"],
                row["unavailable"],
                row["unknown"],
            ]
            counts[1] += row["unavailable"]
            counts[2] += row["unknown"]
        totals[slot["time"]] = counts
    grouped = {**data, "times": times, "availability": list(groups.values())}
    summary = (_slot_summary(data, common),) if include_summary else ()
    if not groups:
        return (grouped, *summary)

    # 已查时段由统计表或空响应给出，避免把整天的时间表再重复一次。
    remaining = {
        "selectable_unchecked": [
            t for t in times["selectable"] if t not in totals and t not in empty
        ],
        "disabled": times["disabled"],
        "unknown": times["unknown"],
    }
    for key in ("elapsed", "ended"):
        if key in times:
            remaining[key] = times[key]
    overview = {**common, "times": remaining, "empty_response": empty}
    if quotes:
        overview["times_by_quote"] = quotes
    meaning = "每个时段的数字依次为[可预约数,不可用数,状态未知数]。empty_response 表示余量未知。"
    meaning += (
        data["meaning"]
        if terminal
        else "不可用原因未知。报价仅含确认可用场地，未报价不代表免费，按具体时段设置 time_range 可查明细。"
    )
    return (
        grouped,
        {**overview, "counts_by_venue": by_venue, "meaning": "分场馆统计。" + meaning},
        {**overview, "counts_by_time": totals, "meaning": "所有场馆合计。" + meaning},
        *summary,
    )


def preview_slots(result: Schedule):
    q = result.query
    slots = result.scoped_slots
    if not (q.campus and q.sport and q.day):
        return None
    if result.catalog and sum(a.matches(q) for a in result.catalog) != 1:
        return None
    if not slots and result.availability == "unchecked":
        return None

    checked = result.checked_at.astimezone(CHINA).replace(second=0, microsecond=0)

    def preview(slot):
        minutes = None
        if slot.state == "可预约":
            start = time.fromisoformat(clocks(slot.time)[0])
            delta = datetime.combine(q.day, start, CHINA) - checked
            minutes = delta // timedelta(minutes=1)
        return SlotPreview(slot.time, slot.state, slot.quote, minutes)

    return SportsPreview(
        q.campus,
        q.sport,
        q.mode,
        q.day,
        checked.strftime("%H:%M"),
        tuple(preview(s) for s in slots),
        q.time_range or "",
        result.availability,
        result.message,
        dates=result.dates,
    )


def register_sports_tool(tools, lookup, working):
    def run(args):
        prior = working.topics.sports if args.previous else None
        if args.position is not None:
            cards = working.topics.sports_cards
            if args.position > len(cards):
                return {"error": "上次展示的场馆中没有这一项，请核对序号或直接指定项目。"}
            prior = cards[args.position - 1]
        elif args.previous and not prior:
            return {"error": "本会话没有上次场馆查询，请提供筛选条件。"}
        fields = prior.model_dump() if prior else {}
        fields.update(args.model_dump(exclude_unset=True, exclude={"previous", "position"}))
        query = VenueSearch.model_validate(fields)
        if query.campus and query.sport and query.day:
            tools.emit(
                Kind.TOOL_PROGRESS,
                tool="query_sports_venues",
                preview=SportsPreview(
                    query.campus, query.sport, query.mode, query.day, "", (), query.time_range or ""
                ),
            )
        try:
            result = lookup(query)
        except SportsError as exc:
            return _failure(exc, stage="场馆查询")
        working.touched.add("sports")
        if any(a.matches(query) for a in result.catalog):
            working.topics.sports = SportsQuery.model_validate(
                result.query.model_dump(exclude={"first_available"})
            )
        data = visible(result)
        # 只为校方实际返回的项目出卡，不能将未验证的查询参数带到下一轮。
        preview = preview_slots(result) if result.catalog else None
        directory_only = preview is None and result.availability == "unchecked"
        return ToolResult.from_payload(
            data,
            details=VenueFinding.from_schedule(result),
            preview=preview,
            item_count=sum(a.matches(result.query) for a in result.catalog)
            if directory_only
            else None,
            compact=compact_views(data, include_summary=True),
        )

    tools.register(
        Tool(
            "query_sports_venues",
            "查深大体育场馆。空参数查项目目录与开放日。可分批对比多个校区、项目，按目录指定 campus、sport、mode 和 day。"
            "first_available=true 查到各馆有可用场地即停，适合初筛。要看更多时段、场号和报价，用 time_range（全天 00:00-24:00）查范围内余量。"
            "两者都省略只查时间表。unavailable 只代表本次筛选暂无可预约，unknown 表示信息不足。",
            Request,
            run,
            nullable=True,
        )
    )


class BookingArgs(SportsQuery):
    campus: str = Field(min_length=1, max_length=32)
    sport: str = Field(
        min_length=1,
        max_length=48,
        description="校方项目名，取目录 options.sport，可能与场馆名或场地名不同",
    )
    day: date
    time_range: str | None = Field(None, description="校方单个完整时段，与 start_time 任选一个")
    start_time: str | None = Field(
        None, pattern=r"^(?:[01]?\d|2[0-3]):[0-5]\d$", description="只知道开始时间时用，如 17:00"
    )
    venue: str | None = Field(
        None, min_length=1, max_length=100, description="场馆全名，唯一时可省略"
    )
    court: str | None = Field(
        None, min_length=1, max_length=100, description="场地名称，唯一时可省略"
    )


class Records(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date | None = None
    offset: int = Field(0, ge=0)
    active_only: bool = False


class Cancel(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reference: str = Field(pattern="^[0-9a-f]{16}$", description="我的预约中目标订单的 reference")


class Rules(BaseModel):
    model_config = ConfigDict(extra="forbid")


def register_booking_tools(tools, bookings, review, check, working):
    from .reservations import PAID, RULE_SOURCE, RULES, UNPAID, Decision, ExistingBooking

    def history(args):
        check()
        try:
            records = bookings.wait(bookings.history(), check)
        except SportsError as exc:
            return _failure(exc, stage="查询本人预约记录")
        items = [
            o.public()
            for o in records
            if (not args.day or o.day == args.day.isoformat())
            and (not args.active_only or o.status in (PAID, UNPAID))
        ]
        working.touched.add("sports")
        page = items[args.offset : args.offset + 20]
        payload = {
            "day": args.day.isoformat() if args.day else None,
            "total": len(items),
            "offset": args.offset,
            "orders": page,
            "next_offset": args.offset + 20 if len(items) > args.offset + 20 else None,
        }
        # 只对明确查询的日期保留简短事实，不把历史全表当作目标订单。
        evidence = None
        if args.day and not args.offset:
            rows = [
                f"{o['time']} · {o['venue'] or o['sport']} {o['court']} · {o['status']}"
                for o in page[:3]
            ]
            kind = "待支付或已生效的" if args.active_only else ""
            summary = f"校方 {args.day} {kind}预约记录共 {len(items)} 条。"
            if rows:
                summary += "\n" + "\n".join(rows)
            if any(o["can_pay"] for o in page[:3]):
                summary += "\n待支付的订单可在「体育场馆 → 我的预约」点「去支付」。"
            evidence = SportsEvidence(summary, args.day)
        return ToolResult.from_payload(payload, details=evidence)

    def propose(args):
        check()
        try:
            if isinstance(args, Cancel):
                job = bookings.cancel(args.reference, operation_id=tools.operation_id)
            else:
                query = SportsQuery.model_validate(
                    args.model_dump(exclude={"venue", "court", "start_time"})
                )
                job = bookings.book(
                    query,
                    args.venue,
                    args.court,
                    start_time=args.start_time,
                    operation_id=tools.operation_id,
                )
            proposal = bookings.wait(job, check)
        except ExistingBooking as exc:
            working.touched.add("sports")
            return ToolResult.local(str(exc), status="existing_order")
        except SportsError as exc:
            return _failure(
                exc, stage="准备取消预约" if isinstance(args, Cancel) else "准备预约", proposal=True
            )
        working.touched.add("sports")
        if not proposal.review.cancel:
            working.topics.sports = query.model_copy(
                update={"mode": proposal.review.mode, "time_range": proposal.review.time}
            )
        check()
        choice = review(proposal.review)
        if not isinstance(choice, Decision):
            state = "暂未取消原预约。" if proposal.review.cancel else "暂未提交预约。"
            return ToolResult.local(f"{state}\n{proposal.review.summary}", status="declined")
        check()
        if not tools.permissions.current():
            return ToolResult.local("会话权限已变化，未提交。", status="cancelled")
        try:
            job = bookings.decide(proposal, choice, run_id=tools.run.run_id)
            receipt = bookings.wait(job, check, writing=True)
        except SportsError as exc:
            return ToolResult.local(str(exc), status="unavailable")
        if receipt.status == "pending_payment" and receipt.payment_ref:
            tools.emit(Kind.PAYMENT, payment_ref=receipt.payment_ref)
        return ToolResult.local(
            receipt.text,
            status=receipt.status,
            operation_id=receipt.operation_id or "",
            committed=receipt.status in ("booked", "pending_payment", "cancelled_order"),
        )

    tools.register(
        Tool(
            "get_sports_rules",
            "查询深大体育场馆开放预订时间、线下售票及费用查询说明。",
            Rules,
            lambda _: {"rules": RULES, "source": RULE_SOURCE},
            reusable=True,
        )
    )
    tools.register(
        Tool(
            "list_sports_bookings",
            "核实本人是否已预约、支付或取消。历史提到出卡或点击不能证明预约成功，疑似重复时按目标日期查校方订单。返回本人订单引用、费用及状态，可按日期和偏移量翻页。",
            Records,
            history,
        )
    )
    if review:
        tools.register(
            Tool(
                "book_sports_venue",
                "用户委托预约时，发起体育场馆预约确认卡。已知校区、项目、日期和开始时间即可调用。先核对本人已有订单，再查余量，"
                "唯一可用场地自动匹配。多选时查 query_sports_venues，用户委托任选时自行挑选。"
                "本工具等待本人点击后才提交，不代付。",
                BookingArgs,
                propose,
                changes_state=True,
            )
        )
        tools.register(
            Tool(
                "cancel_sports_booking",
                "用户委托取消时，取消一笔已有的场馆预约。用 list_sports_bookings 对应订单的 reference，程序出示确认卡后执行。",
                Cancel,
                propose,
                changes_state=True,
            )
        )
