"""仅解析公文通 HTML，不联网。页面结构参考 InfoBoard a4cdb27。"""

import re
from datetime import date, datetime, timedelta, timezone
from urllib.parse import parse_qs, urljoin, urlsplit

from bs4 import BeautifulSoup, Tag

from .schemas import (
    BOARD_HOME,
    CATEGORIES,
    BoardFormatError,
    LoginRequired,
    NoticeDetail,
    NoticePreview,
    NoticeRef,
)

CHINA = timezone(timedelta(hours=8))
_DATE = re.compile(r"(?:(\d{4})[/年-])?(\d{1,2})[/月-](\d{1,2})日?(?:\s+\d{1,2}:\d{2}(?::\d{2})?)?")
_STAMP = re.compile(r"(\d{4})[/年-](\d{1,2})[/月-](\d{1,2})日?\s*(\d{1,2}):(\d{2})(?::(\d{2}))?")
_META = re.compile(r"^(?:撰稿|审核|審核|更新时间|更新于|浏览记录|浏览日志)[：:\s]")


def decode_html(raw: bytes) -> str:
    # 公文通旧页面用 GBK / GB2312，认证页及部分新页面用 UTF-8。
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise BoardFormatError("无法解码公文通网页。")


def _document(html: str) -> BeautifulSoup:
    doc = BeautifulSoup(html, "html.parser")
    title = doc.title.get_text(strip=True) if doc.title else ""
    if re.search(r"统一身份认证|用户登录|登录平台|统一登录", title) or doc.select_one(
        'input[type="password"]'
    ):
        raise LoginRequired("请在浏览器中登录深大公文通，再重新获取。")
    for tag in doc.select("script,style,noscript,template"):
        tag.decompose()
    return doc


def _listing_date(row: Tag | None, today: date) -> date | None:
    if row is None:
        return None
    for cell in reversed(row.find_all("td", recursive=False)):
        match = _DATE.fullmatch(cell.get_text(strip=True))
        if not match:
            continue
        year, month, day = match.groups()
        try:
            value = date(int(year or today.year), int(month), int(day))
            if not year and value > today + timedelta(days=32):
                value = value.replace(year=today.year - 1)
            return value
        except ValueError:
            continue
    return None


def _reference(href: str) -> NoticeRef | None:
    try:
        target = urlsplit(urljoin(BOARD_HOME, href.strip()))
    except ValueError:
        return None
    if target.scheme not in ("http", "https") or target.netloc.lower() != "www1.szu.edu.cn":
        return None
    if target.path.lower() != "/board/view.asp":
        return None
    ids = [
        (k.lower(), v)
        for k, values in parse_qs(target.query).items()
        if k.lower() in ("id", "nid", "aid")
        for v in values
    ]
    if len(ids) != 1 or not re.fullmatch(r"[0-9]{1,20}", ids[0][1]):
        return None
    return NoticeRef(id_key=ids[0][0], notice_id=ids[0][1])


def _field(text: str, names: str) -> str | None:
    match = re.search(rf"(?:{names})\s*[：:][ \t]*([^\r\n]+)", text)
    return match[1].strip() if match else None


def parse_list(
    html: str, category: str | None = None, *, today: date | None = None
) -> list[NoticePreview]:
    """首页按栏目标题分区。栏目页已有明确的分类，直接处理文章链接。"""
    doc = _document(html)
    today = today or datetime.now(CHINA).date()
    current = category
    found = {}
    for tag in doc.find_all(["strong", "a"]):
        if tag.name == "strong":
            heading = tag.get_text(strip=True)
            if not category and heading in CATEGORIES:
                current = heading
            continue
        if not current or not (ref := _reference(tag.get("href", ""))):
            continue
        visible = " ".join(tag.get_text().split())
        hint = tag.get("title", "").strip()
        title = _field(hint, "专题") or visible
        if (
            "\n" not in hint
            and len(hint) >= len(title)
            and not re.match(r"(?:活动时间|时间|地点|专题)[：:]", hint)
        ):
            title = hint
        if not title:
            continue
        location = _field(hint, "地点")
        parts = visible.split("｜")
        if not location and len(parts) >= 3 and parts[0] in ("粤海", "丽湖", "沧海", "罗湖"):
            location = "｜".join(parts[:2])
        found.setdefault(
            ref.notice_id,
            NoticePreview(
                notice_id=ref.notice_id,
                id_key=ref.id_key,
                title=title,
                category=current,
                listed_on=_listing_date(tag.find_parent("tr"), today),
                event_time=_field(hint, "活动时间|时间"),
                location=location,
            ),
        )
    if not found and not (
        category and re.search(r"暂无(?:公文|信息|记录)|没有相关记录", doc.get_text())
    ):
        raise BoardFormatError("未识别到公文列表，请检查阅览权限或网页格式。")
    return list(found.values())


def _stamp(text: str) -> datetime | None:
    if match := _STAMP.search(text):
        try:
            return datetime(*(int(v or 0) for v in match.groups()), tzinfo=CHINA)
        except ValueError:
            pass
    return None


def _body_text(node: Tag) -> str:
    for br in node.find_all("br"):
        br.replace_with("\n")
    for block in node.find_all(["p", "div", "li", "tr", "td", "section", "h1", "h2", "h3"]):
        block.insert_before("\n")
        block.insert_after("\n")
    lines = (" ".join(line.split()) for line in node.get_text().splitlines())
    return "\n".join(line for line in lines if line and not _META.match(line))


def parse_detail(html: str, ref: NoticeRef) -> NoticeDetail:
    doc = _document(html)
    preview = ref if isinstance(ref, NoticePreview) else None
    cells = doc.find_all(
        "td", height=re.compile(r"^300\b"), valign=re.compile("^top$", re.IGNORECASE)
    )
    candidates = [c for c in cells if c.get_text(strip=True) or c.select_one("img,a[href]")]
    body_cell = min(candidates, key=lambda c: len(str(c)), default=None)
    publisher = published = None
    for cell in doc.find_all("td"):
        if cell is body_cell or cell.find("td") or (body_cell and body_cell in cell.parents):
            continue
        text = " ".join(cell.get_text(" ", strip=True).split())
        if len(text) > 200 or _META.match(text) or not (stamp := _stamp(text)):
            continue
        # 发布行有时混有阅览者姓名和编号，不能当作发布单位。
        prefix = _STAMP.split(text, maxsplit=1)[0]
        publisher = re.sub(r"[（(][^()（）]*\d{6,}[^()（）]*[）)]", "", prefix).strip(" ·|") or None
        published = stamp
        break

    if body_cell is None and published:
        body_cell = doc.select_one("article, #content, .content")
    if body_cell is None:
        raise BoardFormatError("未识别到公文正文，可能已撤回或页面格式有变。")
    updated = re.search(r"(?:更新于|更新时间)[：:\s]*([^\n]{10,26})", doc.get_text(" ", strip=True))
    media = bool(body_cell.select_one("img, a[href]"))
    body = _body_text(body_cell)
    if not body and not media:
        raise BoardFormatError("公文正文为空，请打开原文确认。")
    heading = doc.select_one("h1, .title")
    return NoticeDetail(
        notice_id=ref.notice_id,
        id_key=ref.id_key,
        title=preview.title if preview else (heading.get_text(strip=True) if heading else None),
        publisher=publisher,
        published_at=published,
        updated_at=_stamp(updated[1]) if updated else None,
        body=body,
        has_media_or_links=media,
        event_time=_field(body, "活动时间|讲座时间|会议时间|考试时间")
        or (preview.event_time if preview else None),
        location=_field(body, "地点|地址") or (preview.location if preview else None),
    )
