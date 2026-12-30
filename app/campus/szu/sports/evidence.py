"""同一轮场馆查询的公开证据。引用编号与整轮执行记录一致，绝不包含预约凭据。"""

from dataclasses import dataclass, replace

from app.runtime.events import SportsPreview
from app.tools.result import Execution

from .models import Schedule, clocks

_QUERY = "query_sports_venues"
_CHANGES = {"book_sports_venue", "cancel_sports_booking"}


@dataclass(frozen=True, slots=True, repr=False)
class VenueFinding:
    """目录与时段证据的补充信息。时段事实只保存在本轮的 SportsPreview。"""

    scope: str
    conclusion: str
    catalog_size: int = 0
    sampled: bool = False

    @classmethod
    def from_schedule(cls, result: Schedule):
        q = result.query
        count = len(result.catalog)
        if (
            q.day
            and result.dates
            and q.day not in result.dates
            and result.availability == "unavailable"
        ):
            return cls(str(q.day), "暂无可预约。" + result.message, count)
        if not result.catalog or not result.dates:
            return cls("", "校方没有返回完整的项目目录和开放日期，暂时无法核实余量。", count)
        if not any(a.matches(q) for a in result.catalog):
            return cls("", "校方目录中没有匹配的项目，暂时无法核实余量。", count)
        if not result.slots:
            return cls("", "只查到了场馆目录和开放日期，还未核实具体场次的余量。", count)
        return cls("", "", count, getattr(q, "first_available", False))


def _remaining(previous: SportsPreview, newer: SportsPreview) -> SportsPreview | None:
    """后查小区间时保留旧结果中不相交的场次，不把新余量覆盖到别的时段。"""
    if not newer.time_range or newer.time_range == previous.time_range:
        return None
    start, end = clocks(newer.time_range)
    if not previous.slots:
        if previous.time_range:
            left, right = clocks(previous.time_range)
            if end <= left or right <= start:
                return previous
        return None

    # 校方只对完整落入筛选区间内的场次返回余量。
    def covered(slot):
        left, right = clocks(slot.time)
        return start <= left and right <= end

    keep = tuple(slot for slot in previous.slots if not covered(slot))
    if not keep:
        return None
    if keep == previous.slots:
        return previous
    # 原结论可能依赖已被取代的时段。只保留剩余场次能证明的部分。
    states = {s.state for s in keep}
    if "可预约" in states:
        status = "available"
    elif "查余量" in states:
        status = "unchecked"
    elif "未知" in states:
        status = "unknown"
    else:
        status = "unavailable"
    return replace(
        previous, slots=keep, availability=status, message="仅列未被后续查询覆盖的时段。"
    )


def venue_previews(records: list[Execution]) -> dict[int, SportsPreview]:
    """按原始 ref 定位有效快照。跨业务查询不影响编号，场馆操作后余量需重新核实。"""
    snapshots = {}
    for ref, record in enumerate(records, 1):
        if record.cached:
            continue
        if record.name in _CHANGES:
            snapshots.clear()
            continue
        p = record.result.preview
        if (
            record.name != _QUERY
            or record.result.status != "ok"
            or not isinstance(p, SportsPreview)
        ):
            continue
        for old_ref, old in tuple(snapshots.items()):
            if (old.campus, old.sport, old.mode, old.day) != (p.campus, p.sport, p.mode, p.day):
                continue
            if kept := _remaining(old, p):
                snapshots[old_ref] = kept
            else:
                del snapshots[old_ref]
        snapshots[ref] = p
    return snapshots


def venue_overview(records: list[Execution]) -> dict | None:
    """只投影已公开的日期、项目和时段统计，具体场号、分馆报价仍由对应工具提供。"""
    snapshots = venue_previews(records)
    if not snapshots:
        return None
    items = []
    for ref, p in snapshots.items():
        finding = records[ref - 1].result.details
        item = {
            "ref": ref,
            "campus": p.campus,
            "sport": p.sport,
            "mode": p.mode,
            "day": str(p.day),
            "checked_at": p.checked,
            "availability_status": p.availability,
        }
        if p.time_range:
            item["requested_range"] = p.time_range
        if p.slots:
            # 请求可覆盖全天。首末场只是本次实际返回的边界，中间未必连续开放。
            item["first_slot"] = min((s.time for s in p.slots), key=clocks)
            item["last_slot"] = max((s.time for s in p.slots), key=clocks)
        if p.message:
            item["note"] = p.message
        if available := {s.time: s.quote or None for s in p.slots if s.state == "可预约"}:
            item["available"] = available
            item["minutes_to_start"] = {
                s.time: s.minutes_to_start for s in p.slots if s.minutes_to_start is not None
            }
        if unchecked := sum(s.state == "查余量" for s in p.slots):
            item["unchecked"] = unchecked
            if isinstance(finding, VenueFinding) and finding.sampled:
                item["sampled"] = True
        if unknown := sum(s.state == "未知" for s in p.slots):
            item["unknown"] = unknown
        items.append(item)
    latest = next(reversed(snapshots))
    latest_finding = records[latest - 1].result.details
    data = {"open_dates": [str(d) for d in snapshots[latest].dates], "items": items}
    if isinstance(latest_finding, VenueFinding) and latest_finding.catalog_size:
        data["catalog_size"] = latest_finding.catalog_size
    return data


def _summary(p: SportsPreview) -> str:
    # 本机仅在模型无法完成核验时展示事实，不能从时间表推断余量或预约成功。
    if p.availability == "available":
        quotes = {}
        for s in p.slots:
            if s.state == "可预约":
                quotes.setdefault(s.quote, []).append(s.time)
        if quotes:
            text = "可约 " + "，".join(
                "、".join(times) + (f"（{quote}）" if quote else "")
                for quote, times in quotes.items()
            )
            if any(s.state in {"未知", "查余量"} for s in p.slots):
                text += "。其他时段尚未全部核实。"
            return text
    if p.availability == "unavailable":
        return "暂无可预约。" + p.message
    if p.availability == "unchecked":
        return "只查到了时段表，尚未核实余量。"
    if p.availability == "unknown" and p.message:
        return p.message
    return "余量未知。"


def venue_findings(executions: list[Execution]) -> str:
    """只为本轮纯余量查询生成安全备用正文。订单、部分失败和其他领域走各自的核验。"""
    observations = {}
    for record in executions:
        finding = record.result.details
        if (
            record.name != _QUERY
            or record.result.status != "ok"
            or not isinstance(finding, VenueFinding)
        ):
            return ""
        if not record.cached and record.result.preview is None:
            observations[finding.scope] = finding.conclusion
    directory = observations.pop("", "")
    snapshots = venue_previews(executions)
    if not snapshots and not observations:
        return directory
    days = {p.day for p in snapshots.values()}
    groups = {}
    for p in sorted(snapshots.values(), key=lambda p: p.availability != "available"):
        day = str(p.day) if len(days) > 1 else ""
        period = p.time_range if p.availability != "available" else ""
        sport = p.sport + (f"（{p.mode}）" if p.mode else "")
        scope = " · ".join(filter(None, (day, p.campus, sport, period)))
        groups.setdefault(_summary(p), []).append(scope)
    lines = [f"- {'、'.join(scopes)}　{detail}" for detail, scopes in groups.items()]
    lines.extend(f"- {scope}　{note}" for scope, note in observations.items())
    if snapshots:
        # 同日同一查询时刻只说明一次，不重复项目元数据。
        if len(days) == 1:
            heading = f"{next(iter(days)):%m 月 %d 日}的查询结果"
        else:
            heading = "本次查询结果"
        checked = [p.checked for p in snapshots.values() if p.checked]
        if checked:
            stamp = checked[0] if checked[0] == checked[-1] else f"{checked[0]}–{checked[-1]}"
            heading += f"（深圳时间 {stamp} 查询）"
        lines.insert(0, heading + "\n")
        latest = executions[next(reversed(snapshots)) - 1].result.details
        projects = {(p.campus, p.sport, p.mode) for p in snapshots.values()}
        if len(days) == 1 and len(projects) < latest.catalog_size:
            lines.append(
                f"\n已查目录中的 {len(projects)}/{latest.catalog_size} 项，其他项目尚未核实。"
            )
    return "\n".join(lines)
