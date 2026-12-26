"""深大办事知识的统一只读入口。查询不收集个人账号或访问远程站点。"""

from pydantic import BaseModel, ConfigDict, Field

from app.knowledge.catalog import CATALOG, PUBLISHER, source_line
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
    return ToolResult.from_payload(
        {**info, "passages": rows},
        references=tuple(sources),
        item_count=len(rows),
        compact=tuple(
            {**info, "passages": rows[:size], "partial": True}
            for size in range(len(rows) - 1, 0, -1)
        ),
    )


def guide_evidence(codes: tuple[str, ...]) -> list[Execution]:
    matches = reread(codes)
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
            "查深大图书馆纸质书借阅额度、借还手续、自助设备、续借和逾期规则。"
            "提供公开依据，不含个人记录和实时馆藏。可改写问题补查，来源链接由本机附上。",
            GuideQuery,
            lookup,
            reusable=True,
        )
    )


def local_search(query: str) -> str:
    if not query:
        return "目前收录深大图书馆借书、还书和续借指南。试试 /knowledge 续借条件"
    matches = search(query)
    if not matches.passages:
        return "本机指南里没有找到相关内容。目前收录图书馆借书、还书和续借。"
    header = "图书馆指南" if matches.synced_at else "图书馆指南 · 内置摘要"
    parts = [header]
    for p in matches.passages:
        parts.append(f"{CATALOG[p.code].title} · {p.updated}\n{p.text}")
    parts.append(source_line(p.code for p in matches.passages))
    return "\n\n".join(parts)
