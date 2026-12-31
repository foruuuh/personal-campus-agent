"""核对引文、联系方式和原始链接。只接收已经过两次上下文预算裁剪的证据。"""

import json
import re
from dataclasses import dataclass
from typing import Literal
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
from app.runtime.output import ApprovedBody, Revision
from app.runtime.review.prompts import RETRY as _RETRY
from app.runtime.review.protocol import Verdict
from app.tools.registry import ToolRegistry
from app.tools.result import Execution, Source


@dataclass(frozen=True, slots=True)
class Citations:
    notices: tuple[Source, ...]
    guides: tuple[str, ...]


def notice_finding(records: list[Execution], *, notice_requested=False) -> ApprovedBody | None:
    """只显示本轮查到的状态，不把未通过核验的草稿或历史公文当作来源。"""
    if any(e.result.local_reply or e.operation_id for e in records):
        return None
    # 只有核验明确指出公文缺证时，才在混合查询中单独保留公文部分。
    queries = [e for e in records if e.name in {"search_szu_notices", "get_notice_detail"}]
    if not queries or (not notice_requested and len(queries) != len(records)):
        return None
    last = queries[-1]
    result = last.result
    if last.name == "get_notice_detail" and (source := result.source):
        if result.status == "partial":
            data = json.loads(result.content)
            return ApprovedBody(
                f"已找到《{data['title']}》，暂未读到正文。{data['reason']}\n\n原文 · {source.url}"
            )
        if source.body:
            return ApprovedBody(f"已读取《{source.title}》，但摘要未能核实。\n\n原文 · {source.url}")
    if last.name == "search_szu_notices" and result.notice_rows:
        # 普通查询已有本机列表，分析模式的列表只在工具数据里。
        items = json.loads(result.content).get("items")
        return ApprovedBody(
            "已找到公文，以下仅为列表信息，具体内容尚未核实。" + (f"\n\n{items}" if items else "")
        )
    return None


def verify_citations(
    tools: ToolRegistry, text: str, records: list[Execution], response: Verdict
) -> Citations | Revision | Literal["missing_notice"]:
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
            return "missing_notice"
        record = records[cite.ref - 1].result
        rows = (record.source,) if record.source else record.notice_rows
        matches = [row for row in rows if row.supports(cite.quote)]
        if len(matches) != 1:
            return "missing_notice"
        source = matches[0]
        sources[source.url] = source
    if response.verdict == "guide" and not guides:
        return Revision(*_RETRY["missing_guide"])
    # 审阅器也会对附有逐字公文引文的回答返回通用通过标签 ok。
    # 引文仍须逐条命中，notice 仍须至少一条公文证据，链接继续完整核对。
    if response.verdict == "notice" and not sources:
        return "missing_notice"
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
        return "missing_notice"
    if any(host in remaining for host in GUIDE_HOSTS) or (
        guide_only and re.search(r"https?://", remaining)
    ):
        return Revision(*_RETRY["missing_guide"])
    return Citations(tuple(sources.values()), tuple(guides))
