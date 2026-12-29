"""按清单增量同步公开 HTML 和 PDF，不跟随跳转，不访问个人系统。"""

import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from time import sleep
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener

from bs4 import BeautifulSoup, Tag

from app.knowledge.catalog import CATALOG, Document, Guide
from app.knowledge.index import apply_changes, index_path, source_cache
from app.knowledge.library_access import ACCESS_PARSERS
from app.knowledge.library_access import text as _text
from app.knowledge.public_pages import parse_public
from app.knowledge.public_pdf import MAX_PDF_BYTES, parse_pdf

MAX_BYTES = 4_000_000


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def decode_html(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        # www1 仍有 GBK 旧页。只接受可无损解码的正文。
        return data.decode("gb18030")


def _fetch(guide: Guide, etag=None, modified=None):
    if CATALOG.get(guide.code) != guide or guide.parser not in {"library", "public", "pdf"}:
        raise ValueError("只允许更新清单中已配置的公开正文")
    headers = {"User-Agent": "PersonalCampusAgent/1.0 (public guides)"}
    if etag:
        headers["If-None-Match"] = etag
    if modified:
        headers["If-Modified-Since"] = modified
    request = Request(guide.url, headers=headers)
    try:
        response = build_opener(_NoRedirect()).open(request, timeout=15)
    except HTTPError as exc:
        exc.close()
        if exc.code == 304 and (etag or modified):
            return None
        raise
    with response:
        pdf = guide.parser == "pdf"
        supported = ("application/pdf", "application/octet-stream") if pdf else ("text/html",)
        if response.status != 200 or response.headers.get_content_type() not in supported:
            raise ValueError("没有返回公开正文")
        limit = MAX_PDF_BYTES if pdf else MAX_BYTES
        data = response.read(limit + 1)
        if len(data) > limit:
            raise ValueError("页面过大")
        return (
            data if pdf else decode_html(data),
            response.headers.get("ETag"),
            response.headers.get("Last-Modified"),
        )


def download(guide: Guide) -> str | bytes:
    return _fetch(guide)[0]


def _limits(body: Tag) -> str:
    # 前两行是合并表头。先核对借阅列，避免把右侧预约册数误读成外借额度。
    cells = [row.select("td, th") for row in body.select("table tr")]
    rows = [[_text(c) for c in row] for row in cells]
    if (
        len(rows) < 3
        or rows[0][:4] != ["读者类型", "可借总册数", "借书量限（册）", "借书时限（天）"]
        or rows[1][:4] != ["中文", "外文", "一般", "续借"]
    ):
        raise ValueError("借阅权限表头已变化")
    facts = []
    skip = 0
    for i, row in enumerate(rows[2:], 2):
        if skip:
            skip -= 1
            continue
        # 部分读者共用横跨余下各列的说明，不能把本科生额度套在这些读者身上。
        if len(row) == 2 and int(cells[i][1].get("colspan", 1)) > 1:
            span = int(cells[i][1].get("rowspan", 1))
            others = rows[i + 1 : i + span]
            if (
                not row[1]
                or span < 1
                or len(others) != span - 1
                or any(len(r) != 1 or not r[0] for r in others)
            ):
                raise ValueError("借阅权限表合并单元格不完整")
            readers = "、".join([row[0], *(r[0] for r in others)])
            facts.append(f"{readers}的借阅权限{row[1]}。")
            skip = span - 1
            continue
        if len(row) < 6 or not all(v.isdecimal() for v in row[1:6]):
            raise ValueError("借阅权限表数据不完整")
        reader, total, chinese, foreign, days, renewal = row[:6]
        facts.append(
            f"{reader}可借总计{total}册，其中中文书最多{chinese}册、外文书最多{foreign}册，"
            f"一般借期{days}天，续借{renewal}天。"
        )
    notes = body.select_one(".endnote")
    if not notes or not all(any(role in line for line in facts) for role in ("本科生", "研究生")):
        raise ValueError("缺少学生借阅权限或适用范围")
    return "\n".join([*facts, _text(notes)])


def _sections(guide: Guide, body: Tag) -> tuple[str, ...]:
    if guide.code in ACCESS_PARSERS:
        return ACCESS_PARSERS[guide.code](body)
    # 保留一个办理动作的条件与例外。相邻的预借、预约取书及损坏赔偿细则不属于 01.1。
    if guide.code == "S180":
        return (_limits(body),)
    if guide.code == "S182":
        due = body.find("p", recursive=False)
        fine = body.find("strong", string="第四条")
        if not due or not fine or not fine.find_parent("p"):
            raise ValueError("找不到还书和逾期规定")
        return (_text(due) + _text(fine.find_parent("p")),)

    groups = {}
    heading = ""
    for node in body.find_all(recursive=False):
        if node.name in ("h2", "h3", "h4", "h5", "h6"):
            heading = _text(node)
        elif node.name in ("p", "ol", "ul") and _text(node):
            groups.setdefault(heading, []).append(_text(node))

    if guide.code == "S183":
        return ("".join(groups["续借"]),)
    if guide.code == "S184":
        return ("".join(t for h in ("", "使用方法", "操作步骤", "温馨提示") for t in groups[h]),)
    if guide.code == "S185":
        return ("".join(t for h in ("", "三要", "三不要") for t in groups[h]),)
    if guide.code == "S181":
        return tuple(_text(li) for li in body.select(":scope > ol > li"))
    raise ValueError("尚未配置该来源的正文范围")


def parse(guide: Guide, html: str | bytes) -> Document:
    if guide.parser == "pdf" and isinstance(html, bytes):
        return parse_pdf(guide, html)
    if not isinstance(html, str):
        raise ValueError("网页类型不匹配")
    if guide.parser == "public":
        return parse_public(guide, html)
    if guide.parser != "library":
        raise ValueError("该来源没有自动采集正文")
    soup = BeautifulSoup(html, "html.parser")
    title = soup.select_one("h1.page-title")
    body = soup.select_one("main article .field--name-body")
    if not title or _text(title) != guide.title or not body:
        raise ValueError("页面标题或正文不匹配")
    for tag in body.select('script, style, iframe, form, noscript, [hidden], [aria-hidden="true"]'):
        tag.decompose()
    # 有些旧入口仍留在 HTML 里，但馆方已通过内联样式隐藏。
    for tag in body.find_all(
        style=re.compile(
            r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.IGNORECASE
        )
    ):
        tag.decompose()
    revised = body.select_one(".last-revised-on, .sign-info")
    updated = None
    if revised is not None:
        match = re.search(r"更新于\s*(\d{4})年\s*(\d{1,2})月", _text(revised))
        if not match or not 1 <= int(match[2]) <= 12:
            raise ValueError("无法核对馆方更新时间")
        updated = f"{match[1]}-{int(match[2]):02}"
        revised.decompose()
    elif guide.updated is not None:
        raise ValueError("缺失原有的馆方更新时间")
    for br in body.select("br"):
        if not br.find_parent("table"):
            br.replace_with(" ")
    try:
        sections = _sections(guide, body)
    except KeyError as exc:
        raise ValueError("指南缺少必要小节") from exc
    if not sections or sum(map(len, sections)) < 40 or any(not t or len(t) > 700 for t in sections):
        raise ValueError("正文不完整或需要重新划分段落")
    return Document(guide.code, updated, sections)


def collect() -> tuple[Document, ...]:
    documents = []
    for guide in CATALOG.values():
        if guide.parser in {"reviewed", "none"}:
            documents.append(Document(guide.code, guide.updated, (guide.summary,)))
            continue
        if documents:
            sleep(0.5)
        try:
            documents.append(parse(guide, download(guide)))
        except (OSError, HTTPException, ValueError) as exc:
            raise ValueError(
                f"未能核对《{guide.title}》{type(exc).__name__}，保留原索引。"
            ) from exc
    return tuple(documents)


@dataclass(frozen=True)
class SyncReport:
    changed: int
    unchanged: int
    failed: dict[str, str]


def sync(selection: str = "", path: Path | None = None) -> SyncReport:
    """只抓正文，按站点限速。所有网络操作都在获得 SQLite 写锁之前完成。"""
    path = path or index_path()
    groups = defaultdict(list)
    for g in CATALOG.values():
        if selection and selection not in (g.code, g.topic, g.topic.split(".")[0], g.host):
            continue
        if g.parser in {"library", "public", "pdf"}:
            groups[g.host].append(g)
    if not groups:
        raise ValueError("没有匹配的可自动更新来源，请用 sources 查看清单")
    cache = source_cache(path)

    def site(batch):
        results = {}
        failures = {}
        for pos, guide in enumerate(batch):
            if pos:
                sleep(0.6)
            code = guide.code
            try:
                response = _fetch(guide, *cache.get(code, (None, None)))
                if response is None:
                    results[code] = None
                    continue
                raw, etag, modified = response
                results[code] = (parse(guide, raw), etag, modified)
            except (OSError, HTTPException, ValueError, KeyError) as exc:
                failures[code] = (
                    f"HTTP {exc.code}" if isinstance(exc, HTTPError) else type(exc).__name__
                )
        return results, failures

    updates = {}
    errors = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        for results, failures in pool.map(site, groups.values()):
            updates.update(results)
            errors.update(failures)
    rejected = {}
    changed = apply_changes(updates, path, rejected=rejected) if updates else 0
    return SyncReport(changed, len(updates) - changed - len(rejected), errors | rejected)
