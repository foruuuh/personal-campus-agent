"""核对引文、联系方式和原始链接。只接收已经过两次上下文预算裁剪的证据。"""

import re
from dataclasses import dataclass
from urllib.parse import urlsplit

from app.campus.szu.schemas import BOARD_HOME
from app.knowledge.catalog import GUIDE_HOSTS
from app.knowledge.evidence import (
    contact_sources,
    extractive_answer,
    has_only_guides,
    resolve,
    without_emails,
)
from app.runtime.output import Revision
from app.runtime.review.prompts import RETRY as _RETRY
from app.runtime.review.protocol import Verdict
from app.tools.registry import ToolRegistry
from app.tools.result import Execution, Source


@dataclass(frozen=True, slots=True)
class Citations:
    notices: tuple[Source, ...]
    guides: tuple[str, ...]


def verify_citations(
    tools: ToolRegistry, text: str, records: list[Execution], response: Verdict
) -> Citations | Revision:
    sources = {}
    guides = {}
    guide_sources = []
    for cite in response.citations:
        if isinstance(cite.ref, str) or (
            cite.ref <= len(records) and records[cite.ref - 1].result.references
        ):
            guide = resolve(records, cite.ref, cite.quote)
            if not guide:
                return Revision(*_RETRY["missing_guide"])
            guide_sources.append(guide)
            guides[guide.code] = guide.url
            continue
        if cite.ref > len(records):
            return Revision(*_RETRY["missing_notice"])
        record = records[cite.ref - 1].result
        source = record.source
        if not source or not source.supports(cite.quote):
            return Revision(*_RETRY["missing_notice"])
        sources[source.url] = source
    if response.verdict == "guide" and not guides:
        return Revision(*_RETRY["missing_guide"])
    if (response.verdict == "notice") != bool(sources):
        return Revision(*_RETRY["missing_notice"])
    guide_only = bool(guides or tools.executions) and has_only_guides(records)
    if guide_only:
        extra = contact_sources(text, guide_sources, records)
        if extra is None:
            proof = extractive_answer(records, response.citations)
            return Revision(
                "请仅保留本轮引用原文中明确列出的电话、分机或邮箱，不换算。按所问岗位简答。",
                proof.answer if proof else "没有核实到对应的联系方式。",
            )
        tools.evidence.include(extra, text)
        guides.update((source.code, source.url) for source in extra)
    # 只认可本轮证据对应的公文或指南链接，不能用历史中出现过的网址代替。
    remaining = text
    for url in (*sources, *guides.values()):
        # 校验链接边界，不能把 id=12 当成 id=123 或额外查询参数的证据。
        remaining = re.sub(
            r"""(?<![\w./?&=%#@+-])"""
            + re.escape(url)
            + r"""(?=$|[\s)>\]）】。，；、！？”"'»\x60])""",
            "",
            remaining,
        )
    remaining = without_emails(remaining).casefold()
    if urlsplit(BOARD_HOME).hostname in remaining:
        return Revision(*_RETRY["missing_notice"])
    if any(host in remaining for host in GUIDE_HOSTS) or (
        guide_only and re.search(r"https?://", remaining)
    ):
        return Revision(*_RETRY["missing_guide"])
    return Citations(tuple(sources.values()), tuple(guides))
