"""只读场次的公开事实。与订单、预约回执及模型草稿分开。"""

from dataclasses import dataclass

from app.tools.result import Execution

from .models import Schedule


@dataclass(frozen=True, slots=True, repr=False)
class VenueFinding:
    scope: str
    conclusion: str

    @classmethod
    def from_schedule(cls, result: Schedule):
        q = result.query
        # 球场编号、校方内部代码、模型传来的未匹配项目名都不进入备用回答。
        matches = [a for a in result.catalog if a.matches(q)]
        if (
            q.day
            and result.dates
            and q.day not in result.dates
            and result.availability == "unavailable"
        ):
            return cls(str(q.day), "暂无可预约。" + result.message)
        if not q.day or not q.sport or not q.campus or len(matches) != 1:
            if not result.catalog or not result.dates:
                return cls("", "校方没有返回完整的项目目录和开放日期，暂时无法核实余量。")
            if not matches:
                return cls("", "校方目录中没有匹配的项目，暂时无法核实余量。")
            return cls("", "只查到了场馆目录和开放日期，还未核实具体场次的余量。")
        entry = matches[0]
        scope = " · ".join(
            filter(None, (entry.campus, entry.sport, entry.mode, str(q.day), q.time_range))
        )
        match result.availability:
            case "unavailable":
                conclusion = "暂无可预约。" + result.message
            case "unknown":
                conclusion = result.message or "余量未知。"
            case "available":
                times = [s.time for s in result.scoped_slots if s.state == "可预约"]
                conclusion = "已查到可约时段 " + "、".join(times) if times else "余量待核实。"
            case _:
                conclusion = "只查到了场次表，还未核实场地余量。"
        return cls(scope, conclusion)


def venue_findings(executions: list[Execution]) -> str:
    """仅处理本轮纯场馆查询。相同筛选采用最后一次结果，不把查过的项目外推到全校。"""
    observations = {}
    for execution in executions:
        finding = execution.result.details
        if (
            execution.name != "query_sports_venues"
            or execution.result.status != "ok"
            or not isinstance(finding, VenueFinding)
        ):
            return ""
        if not execution.cached:
            observations[finding.scope] = finding.conclusion
    directory = observations.pop("", "")
    if not observations:
        return directory
    groups = {}
    for scope, conclusion in observations.items():
        groups.setdefault(conclusion, []).append(scope)
    lines = [f"- {'、'.join(scopes)}　{conclusion}" for conclusion, scopes in groups.items()]
    return "\n".join(lines) + "\n\n以上仅含本次查询范围，其他项目尚未核实。"
