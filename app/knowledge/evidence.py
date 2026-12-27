"""只从本轮实际取到的指南中定位引文。模型负责选依据，程序核对出处。"""

import re
from collections.abc import Iterable
from typing import NamedTuple
from unicodedata import normalize

from app.knowledge.catalog import CATALOG, SECTION_BREAK, source_line
from app.tool_result import Execution, Source


def contact_values(text: str) -> set[str]:
    """识别字面标识符，避免把分机号误当作某个长号码的子串。"""
    plain = normalize("NFKC", text).replace("*", "").replace("`", "")
    plain = re.sub(r"(?<!\d)(\d{4}) (\d{4})(?!\d)", r"\1\2", plain)
    values = set(re.findall(r"[\w.+-]+@[\w.-]+\.[a-z]{2,}", plain, re.ASCII | re.IGNORECASE))
    values.update(re.findall(r"(?<!\d)(?:\d{5}|\d{7,8}|\d{11})(?!\d)", plain))
    values.update(re.findall(r"分机\s*:?\s*(\d{3,4})(?!\d)", plain))
    return values


def missing_contacts(text: str, sources: Iterable[Source]) -> set[str]:
    """只核对号码与邮箱。岗位、身份和校区是否相符仍由模型判断。"""
    missing = contact_values(text)
    for source in sources:
        missing.difference_update(contact_values(source.body))
    return missing


def contact_sources(
    text: str, cited: list[Source], records: list[Execution]
) -> list[Source] | None:
    """模型漏引联系方式时，只补充本轮已核对且唯一匹配的出处。"""
    extra = {}
    for value in sorted(missing_contacts(text, cited)):
        matches = {
            source.code: source
            for record in records
            for source in record.result.references
            if _approved(source) and value in contact_values(source.body)
        }
        if len(matches) != 1:
            return None
        extra.update(matches)
    return list(extra.values())


def _approved(source: Source) -> bool:
    guide = CATALOG.get(source.code)
    return guide is not None and (source.title, source.url) == (guide.title, guide.url)


def resolve(records: list[Execution], ref: int | str, quote: str) -> Source | None:
    # 兼容复核模型用工具序号或页面标题定位。跨页出现的同一句不能猜出处。
    entries = records[ref - 1 : ref] if isinstance(ref, int) else records
    matches = {
        src.code: src
        for entry in entries
        for src in entry.result.references
        if _approved(src)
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
    # 一条 FAQ 中问题常限定身份，回答可能有多句。截掉问题会丢掉适用对象。
    line_start = body.rfind("\n", 0, start) + 1
    if "\n" not in quote and (body.startswith("问：", line_start) or contact_values(quote)):
        return body[line_start:].partition("\n")[0]
    # 章节内的附加条件可能在下一行。按采集时的段落边界取证，不把例外截掉。
    block = next((part for part in body.split(SECTION_BREAK) if quote in part), "")
    if "\n" in block and len(block) <= 700:
        return block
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
        if source and (text := excerpt(source, cite.quote)):
            selected.setdefault(source.code, {})[text] = None
    if not selected:
        return None
    answer = "\n\n".join(
        [
            "我能核对以下公开信息，无法查看你的个人办证或借阅状态。",
            *(
                f"《{CATALOG[code].title}》\n" + "\n".join(parts)
                for code, parts in selected.items()
            ),
            source_line(selected),
        ]
    )
    return GuideRecovery(" ".join(CATALOG[code].title for code in selected), answer)
