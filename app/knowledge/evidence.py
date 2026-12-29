"""只从本轮实际取到的指南中定位引文。模型负责选依据，程序核对出处。"""

import re
from collections.abc import Iterable
from typing import NamedTuple
from unicodedata import normalize

from app.knowledge.catalog import CATALOG, SECTION_BREAK, source_line
from app.tools.result import Execution, Source
from app.runtime.working_memory import NoticeFocus

_EMAIL = re.compile(r"[\w.+-]+[ \t]*@[ \t]*[\w.-]+\.[a-z]{2,}", re.ASCII | re.IGNORECASE)


def has_only_guides(records: Iterable[Execution]) -> bool:
    """只判断证据范围，不删记录，避免改变审阅器看到的引用序号。"""
    found = False
    for record in records:
        if record.name in {"search_campus_guides", "cached_campus_guides"}:
            found = True
            continue
        result = record.result
        if result.local_reply and not result.source and not result.references:
            continue
        # 翻到末页也会返回 empty，只有整个查询零匹配才没有公文证据。
        if not (
            record.name == "search_szu_notices"
            and result.status == "empty"
            and result.source is None
            and not result.references
            and isinstance(result.details, NoticeFocus)
            and result.details.total == 0
        ):
            return False
    return found


def without_emails(text: str) -> str:
    """部门邮箱也使用官网域名，核验草稿链接时跳过邮箱地址。"""
    return _EMAIL.sub("", text)


def contact_values(text: str) -> set[str]:
    """识别字面标识符，避免把分机号误当作某个长号码的子串。"""
    plain = normalize("NFKC", text).replace("*", "").replace("`", "")
    # 部门网站常有 5 到 8 位的文章编号，不能把网址中的数字当成联系电话。
    plain = re.sub(r"https?://[!-~]+", "", plain, flags=re.IGNORECASE)
    # 对照官网常见的 0755-2653 6235 和 2653-6500 两种座机格式，区号和学年另计。
    plain = re.sub(
        r"(?<!\d)(?!(?:19|20)\d\d[- ](?:19|20)\d\d)([1-9]\d{3})[- ](\d{4})(?!\d)",
        r"\1\2",
        plain,
    )
    values = {"".join(value.split()) for value in _EMAIL.findall(plain)}
    plain = without_emails(plain)
    values.update(re.findall(r"(?<!\d)(?:\d{5}|\d{7,8}|\d{11})(?!\d|\s*元)", plain))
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


def candidate_links(records: Iterable[Execution]) -> str:
    """生成或复核超时时，只供用户自行查阅。无需模型，也不生成已核验的来源尾注。"""
    links = dict.fromkeys(
        f"[{source.title}]({source.url})"
        for record in records
        if record.name == "search_campus_guides"
        for source in record.result.references
        if _approved(source)
    )
    return "\n\n候选资料（尚未核验）\n" + "\n".join(f"- {s}" for s in links) if links else ""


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
    if "\n" not in quote and (
        body.startswith("问：", line_start) or ("\n" in body and contact_values(quote))
    ):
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
    if not has_only_guides(records):
        return None
    selected = {}
    for cite in citations:
        source = resolve(records, cite.ref, cite.quote)
        if source and (text := excerpt(source, cite.quote)):
            selected.setdefault(source.code, {})[text] = None
    if not selected:
        return None
    # 草稿仍有冲突时不推测用户要查个人状态。短句可逐字展示，长条款只给出处，
    # 既不把全文当作答案，也不截断条件、例外或否定语。
    remaining = 320
    lines = []
    for code, parts in selected.items():
        for text in parts:
            if len(text) <= min(remaining, 160) and CATALOG[code].kind != "entry":
                lines.append(f"- 《{CATALOG[code].title}》原文摘录\n  {text}")
                remaining -= len(text)
    answer = "\n\n".join(
        ["这次没能核实完整答案。以下来源可供核对。", *lines, source_line(selected)]
    )
    return GuideRecovery(" ".join(CATALOG[code].title for code in selected), answer)
