"""只从本轮实际取到的指南中定位引文。模型负责选依据，程序核对出处。"""

from typing import NamedTuple

from app.knowledge.catalog import CATALOG, source_line
from app.tool_result import Execution, Source


def resolve(records: list[Execution], ref: int | str, quote: str) -> Source | None:
    # 兼容复核模型用工具序号或页面标题定位。跨页出现的同一句不能猜出处。
    entries = records[ref - 1 : ref] if isinstance(ref, int) else records
    matches = {
        src.code: src
        for entry in entries
        for src in entry.result.references
        if src.code in CATALOG
        and (src.title, src.url) == (CATALOG[src.code].title, CATALOG[src.code].url)
        and (isinstance(ref, int) or ref in (src.title, src.code))
        and src.supports(quote)
    }
    return next(iter(matches.values())) if len(matches) == 1 else None


def excerpt(source: Source, quote: str) -> str:
    """用索引中的整句保留否定、条件和适用对象，不把模型截取的半句话当成结论。"""
    body = source.body
    if not quote.strip() or body.count(quote) != 1:
        return ""
    start = body.index(quote)
    end = start + len(quote)
    while start and body[start - 1] not in "。！？\n":
        start -= 1
    while end < len(body) and body[end - 1] not in "。！？\n":
        end += 1
    return body[start:end].strip()


class GuideRecovery(NamedTuple):
    titles: str
    answer: str


def extractive_answer(records: list[Execution], citations) -> GuideRecovery | None:
    """连续两稿无法通过复核时，仅展示能在公开指南中逐字定位的依据。"""
    if not records or any(
        e.name not in {"search_campus_guides", "cached_campus_guides"} for e in records
    ):
        return None
    selected = {}
    for cite in citations:
        source = resolve(records, cite.ref, cite.quote)
        if source and source.code not in selected and (text := excerpt(source, cite.quote)):
            selected[source.code] = f"《{source.title}》\n{text}"
    if not selected:
        return None
    answer = "\n\n".join(
        [
            "我能核对以下公开条款，无法查看你的个人借阅记录。",
            *selected.values(),
            source_line(selected),
        ]
    )
    return GuideRecovery(" ".join(CATALOG[code].title for code in selected), answer)
