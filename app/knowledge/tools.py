"""深大办事知识的统一只读入口。查询不收集个人账号或访问远程站点。"""

from dataclasses import replace
from itertools import zip_longest
from typing import Annotated
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field

from app.runtime.events import GuidePreview
from app.knowledge.catalog import CATALOG, SECTION_BREAK, source_line
from app.knowledge.evidence import contact_values, has_only_guides, missing_contacts
from app.knowledge.index import Matches, Passage, reread, search
from app.knowledge.retrieval import DEFAULT_LIMIT
from app.knowledge.store import paragraph_key
from app.tools.registry import Tool, ToolRegistry
from app.tools.result import Execution, Source, ToolResult
from app.runtime.working_memory import WorkingMemory


class GuideQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    query: str = Field(
        min_length=1,
        max_length=200,
        description="主问题，保留适用身份、校区、学年。比较不同人群时先填其中一个群体的问题。",
    )
    aspects: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list,
        max_length=3,
        description="其余独立子问题或对比对象，每项写成可单独检索的具体问题。与主问题一起批量查询。",
    )
    within: list[Annotated[str, Field(min_length=1, max_length=12)]] = Field(
        default_factory=list,
        max_length=DEFAULT_LIMIT,
        description="定向补读已见页面的 code，含上轮引用清单。按问题定位相关章节，留空则全库检索。",
    )
    overview: bool = Field(
        default=False,
        description="需要简明指南、流程、对比时用 true，优先取核心条款，各问题均有出处后直接整理要点并复核。仍需探索或有其他任务时用 false。",
    )


def _basis(passage: Passage) -> str:
    if CATALOG[passage.code].kind == "entry":
        return "仅供导航"
    return "已同步正文" if passage.synced_at else "内置摘要"


def _evidence(
    matches: Matches,
    *,
    coverage: list[dict] | None = None,
    preview: GuidePreview | None = None,
    overview: bool = False,
) -> ToolResult:
    rows = []
    sources = []
    for p in matches.passages:
        g = CATALOG[p.code]
        # 同一批片段可能来自不同部门、不同次同步，按页保留来源和时间。
        rows.append(
            {
                "code": p.code,
                "title": g.title,
                "publisher": g.publisher,
                "topic": g.topic,
                "scope": g.scope,
                "kind": g.kind,
                "basis": _basis(p),
                "updated": p.updated,
                "synced_at": p.synced_at,
                "text": p.text,
            }
        )
        sources.append(Source(g.url, g.title, (), body=p.text, code=p.code))

    info = {
        "status": "ok" if rows else "empty",
        "source": "深大公开办事指南",
        "synced_at": matches.synced_at,
    }
    if coverage is not None:
        info["coverage"] = coverage
        if not rows and any(q["codes"] for q in coverage):
            info["status"] = "ok"
            info["progress"] = (
                "本次没有新证据。优先综合已有资料，说明未覆盖的部分。只有缺少具体原文才用 within 补读。"
            )
    if matches.hybrid:
        info["retrieval"] = "混合检索候选。按 scope 和原文判断是否适用。"
    if preview is None and sources:
        preview = GuidePreview(source_line([sources[0].code]))

    def shortened(kept: list[dict], *, minimal: bool = False) -> dict:
        view = {} if minimal else dict(info)
        if "coverage" in view:
            # 匹配到页面和交付正文是两件事，省略的页面只提供补读入口。
            available = {row["code"] for row in kept}
            view["coverage"] = [
                {**item, "codes": [code for code in item["codes"] if code in available]}
                for item in view["coverage"]
            ]
        if omitted := rows[len(kept) :]:
            view["deferred_codes"] = list(dict.fromkeys(row["code"] for row in omitted))
        return {**view, "passages": kept, "partial": True}

    compact = [shortened(rows[:size]) for size in range(len(rows) - 1, 0, -1)]
    if rows:
        # 即使只有一页，也可以压缩元数据。保留身份、来源性质和原文。
        keys = ("code", "title", "scope", "kind", "basis", "updated", "text")
        compact.append(shortened([{k: rows[0][k] for k in keys}], minimal=True))
    payload = {**info, "passages": rows}
    if rows and overview:
        # 提醒模型以用户的问题为纲，不把检索时自行扩展的关键词都当作交付项。
        payload["progress"] = (
            "已取回概览依据。用几个短句回答用户原问题即可，非用户指定的支线留给追问。"
            "可按‘共同动作、各对象特有要求’组织。只在原问题缺少关键证据时补查。"
        )
    return ToolResult.from_payload(
        payload,
        references=tuple(sources),
        item_count=len(rows),
        preview=preview,
        compact=tuple(compact),
    )


def _key(text: str) -> str:
    return " ".join(normalize("NFKC", text).split()).casefold()


class GuideResearch:
    """一次提问一个实例。模型决定问题和深读对象，本机只管理已实际交付的证据。"""

    def __init__(self, tools: ToolRegistry, working: WorkingMemory):
        self.tools = tools
        self.working = working
        self.cache: dict[tuple[tuple[str, ...], str, bool], Matches] = {}
        self.store = tools.evidence

    def __call__(self, args: GuideQuery) -> ToolResult:
        # 同一只读注册表可以服务多个问题，上一轮的检索缓存与页面编号随运行状态失效。
        if self.store is not self.tools.evidence:
            self.store = self.tools.evidence
            self.cache.clear()
        self.store.brief_requested = False
        within = tuple(dict.fromkeys(args.within))
        before = {key.code for key in self.store.selected}
        if set(within) - before - set(self.store.previous_codes):
            return ToolResult.from_payload(
                {"error": "请使用本轮已返回或上轮引用的页面编号，或留空重新检索。"}
            )
        self.working.touched.add("guides")
        topics = list({_key(q): q for q in (args.query, *args.aspects)}.values())
        batches = []
        for i, query in enumerate(topics):
            self.tools.permissions.check_cancelled()
            # 定向概览先取共用流程，再读用户指定的细节。单个补查问题仍精准定位章节。
            overview = args.overview and (not within or (i == 0 and len(topics) > 1))
            lookup = (within, _key(query), overview)
            if lookup not in self.cache:
                if within and overview:
                    self.cache[lookup] = reread(within, query=query, overview=True)
                elif within:
                    self.cache[lookup] = reread(within, query=query)
                elif overview:
                    self.cache[lookup] = search(query, overview=True)
                else:
                    self.cache[lookup] = search(query)
            batches.append(self.cache[lookup])
            self.store.retrieved.update(
                paragraph_key(p.code, text)
                for p in self.cache[lookup].passages
                for text in p.text.split(SECTION_BREAK)
                if text.strip()
            )

        # 轮流给各个子问题分配证据空间，避免第一个子问题耗尽整次预算。
        # 同一次返回内不重复。跨调用只对模型实际读到的片段去重，允许补读被裁掉的片段。
        # 同一批并行请求在下次发送前也要去重。被预算裁掉的段落届时重新变为可读。
        visible = self.store.retained | self.store.staged
        selected = []
        for layer in zip_longest(*(batch.passages for batch in batches)):
            for passage in layer:
                if len(selected) >= DEFAULT_LIMIT:
                    break
                if passage is None:
                    continue
                fresh = []
                for part in passage.text.split(SECTION_BREAK):
                    key = paragraph_key(passage.code, part)
                    if part.strip() and key not in visible:
                        fresh.append(part)
                        visible.add(key)
                        self.store.staged.add(key)
                        self.store.selected.add(key)
                if fresh:
                    selected.append(replace(passage, text=SECTION_BREAK.join(fresh)))
            if len(selected) >= DEFAULT_LIMIT:
                break

        coverage = []
        for query, batch in zip(topics, batches, strict=True):
            codes = dict.fromkeys(
                p.code
                for p in batch.passages
                if any(paragraph_key(p.code, t) in visible for t in p.text.split(SECTION_BREAK))
            )
            coverage.append({"query": query, "codes": list(codes)})
        codes = tuple(dict.fromkeys(code for item in coverage for code in item["codes"]))
        self.store.brief_requested = (
            args.overview and bool(selected) and all(item["codes"] for item in coverage)
        )
        new = tuple(code for code in codes if code not in before)
        preview = GuidePreview(
            source_line([(new or codes)[0]]) if codes else "",
            topics[0],
            codes,
            new,
            tuple(topics[1:]),
        )
        stamps = {p.synced_at for p in selected}
        matches = Matches(
            tuple(selected),
            stamps.pop() if len(stamps) == 1 else None,
            next((b.ranking for b in batches if b.hybrid), ()),
        )
        return _evidence(matches, coverage=coverage, preview=preview, overview=args.overview)


def guide_evidence(
    codes: tuple[str, ...],
    draft: str = "",
    current: list[Execution] | None = None,
    *,
    question: str = "",
) -> list[Execution]:
    # 有新查询时，只有草稿沿用了一条本次结果未覆盖的联系方式才需重读旧出处。
    # 只在紧邻两轮均为公开指南时补证，避免把历史回答或无关页面当作佐证。
    missing: set[str] = set()
    if current:
        if not has_only_guides(current):
            return []
        missing = missing_contacts(draft, (s for e in current for s in e.result.references))
        if not missing:
            return []
    # 多部门的办事细则可能很长。按本轮问题重读上次出处，沿用联系方式时定位到号码本身。
    matches = reread(codes, query=" ".join(sorted(missing)) or question)
    if missing:
        relevant = tuple(p for p in matches.passages if contact_values(p.text) & missing)
        matches = replace(matches, passages=relevant)
    if not matches.passages:
        return []
    return [Execution("guide_context", "cached_campus_guides", _evidence(matches), cached=True)]


def register_knowledge_tool(tools: ToolRegistry, working: WorkingMemory):
    tools.register(
        Tool(
            "search_campus_guides",
            "查询深大公开办事指南，涵盖图书馆与学习空间、网络账号与校园卡、校园生活、"
            "本科教务、研究生培养与科研、奖助与缴费、毕业档案与就业、招生交流、校历与部门。"
            "概览或人群比较用 overview=true。按用户问到的主题或人群拆题，query 和 aspects 分别检索、合并去重。"
            "coverage 列出每项命中，passages 提供新增原文和上下文。"
            "已有出处可用 within 直读具体章节。deferred_codes 仅有编号。entry 仅指向入口。"
            "个人记录、实时余量和最新公文需另查。",
            GuideQuery,
            GuideResearch(tools, working),
        )
    )


def local_search(query: str) -> str:
    if not query:
        return "输入办事事项查询深大公开指南，例如 /knowledge 校园卡挂失"
    matches = search(query)
    if not matches.passages:
        return "没有找到相关指南。试试具体事项、学院或校区名称。"
    header = "深大办事指南"
    if matches.hybrid:
        header += " · 混合检索候选"
    parts = [header]
    for p in matches.passages:
        guide = CATALOG[p.code]
        label = f"{guide.title} · {guide.publisher} · {_basis(p)}"
        if p.updated:
            label += f" · {p.updated}"
        if guide.scope:
            label += f"\n{guide.scope}"
        parts.append(f"{label}\n{p.text}")
    parts.append(source_line(p.code for p in matches.passages))
    return "\n\n".join(parts)
