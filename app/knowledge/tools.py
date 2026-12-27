"""深大办事知识的统一只读入口。查询不收集个人账号或访问远程站点。"""

from dataclasses import replace

from pydantic import BaseModel, ConfigDict, Field

from app.knowledge.catalog import CATALOG, PUBLISHER, source_line
from app.knowledge.evidence import contact_values, missing_contacts
from app.knowledge.index import Matches, reread, search
from app.tool_registry import Tool, ToolRegistry
from app.tool_result import Execution, Source, ToolResult
from app.working_memory import WorkingMemory


class GuideQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    query: str = Field(
        min_length=1,
        max_length=200,
        description="用当前话题补全追问，写出要查的具体事项、适用身份和条件。",
    )


def _evidence(matches: Matches) -> ToolResult:
    rows = []
    sources = []
    for p in matches.passages:
        g = CATALOG[p.code]
        rows.append({"title": g.title, "updated": p.updated, "text": p.text})
        sources.append(Source(g.url, g.title, (), body=p.text, code=p.code))

    info = {
        "status": "ok" if rows else "empty",
        "source": PUBLISHER + ("公开指南" if matches.synced_at else "公开指南内置摘要"),
        "synced_at": matches.synced_at,
    }
    if matches.hybrid:
        info["retrieval"] = "混合检索候选。相似页面可能不含答案，引用前核对问题所需的条件。"
    return ToolResult.from_payload(
        {**info, "passages": rows},
        references=tuple(sources),
        item_count=len(rows),
        compact=tuple(
            {**info, "passages": rows[:size], "partial": True}
            for size in range(len(rows) - 1, 0, -1)
        ),
    )


def guide_evidence(
    codes: tuple[str, ...], draft: str = "", current: list[Execution] | None = None
) -> list[Execution]:
    # 有新查询时，只有草稿沿用了一条本次结果未覆盖的联系方式才需重读旧出处。
    # 只在紧邻两轮均为公开指南时补证，避免把历史回答或无关页面当作佐证。
    missing: set[str] = set()
    if current:
        if any(e.name != "search_campus_guides" for e in current):
            return []
        missing = missing_contacts(draft, (s for e in current for s in e.result.references))
        if not missing:
            return []
    matches = reread(codes)
    if missing:
        relevant = tuple(p for p in matches.passages if contact_values(p.text) & missing)
        matches = replace(matches, passages=relevant)
    if not matches.passages:
        return []
    return [Execution("guide_context", "cached_campus_guides", _evidence(matches), cached=True)]


def register_knowledge_tool(tools: ToolRegistry, working: WorkingMemory):
    def lookup(args: GuideQuery) -> ToolResult:
        result = _evidence(search(args.query))
        working.touched.add("guides")
        return result

    tools.register(
        Tool(
            "search_campus_guides",
            "查深大图书馆公开指南：入馆和来访、读者证开通与故障、各馆咨询渠道、新生培训，"
            "以及借还书、续借、自助设备和逾期规则。可结合身份、校区和具体事项补查。"
            "不含个人状态或实时馆藏，链接由本机附上。",
            GuideQuery,
            lookup,
            reusable=True,
        )
    )


def local_search(query: str) -> str:
    if not query:
        return "可查图书馆入馆、读者证、咨询和借还书指南。试试 /knowledge 读者证挂失"
    matches = search(query)
    if not matches.passages:
        return "没有找到相关内容。可查图书馆入馆、读者证、咨询和借还书指南。"
    header = "图书馆指南" if matches.synced_at else "图书馆指南 · 内置摘要"
    if matches.hybrid:
        header += " · 混合检索候选"
    parts = [header]
    for p in matches.passages:
        label = CATALOG[p.code].title
        if p.updated:
            label += f" · {p.updated}"
        parts.append(f"{label}\n{p.text}")
    parts.append(source_line(p.code for p in matches.passages))
    return "\n\n".join(parts)
