"""公开办事正文的格式适配。只读取命中的正文区，不跟随链接或下载附件。"""

import re
from datetime import date

from bs4 import BeautifulSoup, Tag

from app.knowledge.catalog import Document, Guide
from app.knowledge.library_access import text

_VSB = re.compile(r"^vsb_content(?:_\d+)?$")
_DAY = re.compile(r"(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})(?:日|\b)")
_HIDDEN = re.compile(r"(?:^|;)\s*(?:display\s*:\s*none|visibility\s*:\s*hidden)\b", re.I)
_TARGET = 385


def _title(soup: BeautifulSoup) -> str:
    node = soup.select_one("h1.page-title") or soup.title or soup.h1
    title = re.split(r"[-|—]\s*深圳大学", text(node), maxsplit=1)[0].strip() if node else ""
    if not title or title in {"系统提示", "统一身份认证", "登录", "访问受限", "安全验证"}:
        raise ValueError("未找到公开页面标题")
    return title


def public_title(html: str) -> str:
    """建清单时保存实际网页题名，以便下次独立核对。"""
    return _title(BeautifulSoup(html, "html.parser"))


def _bodies(soup: BeautifulSoup, title: str) -> list[Tag]:
    # 站群系统中 form 有时包裹整篇文章，应先定位正文，再剔除正文里的表单。
    bodies = soup.select("main article .field--name-body:not(.field-in-charge)") or soup.find_all(
        id=_VSB
    )
    if not bodies:
        bodies = soup.select(".v_news_content")
    if not bodies:
        # 老版信息中心的表格在标题行后放正文。严禁读取外层布局中的访客 IP 等页脚。
        cells = soup.select('table[style*="word-break:break-all"] > tr > td')
        bodies = [b for a, b in zip(cells, cells[1:]) if text(a) == title and text(b)]
    # 校级汇总页可能有多个同级的 VSB 栏目。其他模板均应唯一。
    if not bodies or (
        len(bodies) > 1 and (not bodies[0].get("id") or len({b.get("id") for b in bodies}) != 1)
    ):
        raise ValueError("未能唯一确定正文栏")
    return bodies


def _updated(body: Tag) -> str | None:
    # 正文里的申请截止日、历史日期等均不作为网页的发布日期。
    note = body.find(string=re.compile(r"(?:本页更新于|最后修订于|更新于)\s*20\d\d年"))
    if note:
        if match := _DAY.search(note):
            return date(*map(int, match.groups())).isoformat()
        if match := re.search(r"(20\d\d)年(\d{1,2})月", note):
            return date(int(match[1]), int(match[2]), 1).isoformat()[:7]
    for line in body.find_all_previous(string=True, limit=30):
        value = line.strip()
        if not value or line.parent.name not in {"span", "i", "div", "p", "time", "li", "td"}:
            continue
        if match := _DAY.search(value):
            prefix = value[: match.start()].strip(" \t\n：:")
            if not prefix or prefix.endswith(("时间", "日期", "发表于", "发布于", "更新于")):
                return date(*map(int, match.groups())).isoformat()
    return None


def _grid(table: Tag):
    """恢复单元格坐标。超限、缺列或重叠时拒绝整页，避免将条件配给其他读者。"""
    rows = table.find_all("tr")
    if len(rows) > 1024:
        raise ValueError("表格过长")
    grid = [{} for _ in rows]
    for i, tr in enumerate(rows):
        j = 0
        for cell in tr.find_all(["td", "th"], recursive=False):
            while j in grid[i]:
                j += 1
            w, h = int(cell.get("colspan", 1)), int(cell.get("rowspan", 1))
            if w < 1 or h < 1 or i + h > len(rows) or j + w > 64:
                raise ValueError("表格跨度越界")
            for line in grid[i : i + h]:
                for col in range(j, j + w):
                    if col in line:
                        raise ValueError("表格单元格重叠")
                    line[col] = cell
            j += w
    width = max(map(len, grid), default=0)
    for i, row in enumerate(grid):
        if not row or not rows[i].find(["td", "th"], recursive=False):
            continue
        if set(row) != set(range(width)):
            raise ValueError("表格缺列")
        yield rows[i], [row[j] for j in range(width)]


def _table(table: Tag) -> str:
    # 合并列只输出一次，并保留所跨各列的表头。换段时仍可核对同一行的校区和日期。
    header, subheader = [], []
    lines = []
    group = subgroup = ""
    header_rows = 0
    for tr, cells in _grid(table):
        unique = [c for i, c in enumerate(cells) if i == 0 or c is not cells[i - 1]]
        values = [text(c) for c in unique]
        if not any(values):
            continue
        # 分组行和编号子表的列名可与总表不同，例如同一张表按学年分组。
        if not lines and not group and "title-on" in table.get("class", []):
            group = "：".join(values)
            continue
        if len(cells) > 1 and len(unique) == 1 and len(values[0]) < 72:
            group, subgroup, subheader = values[0], "", []
            continue
        if header and len(cells) >= 3 and re.match(r"^[一二三四五六七八九十\d]+、", values[0]):
            if values[0][0].isdigit():
                subgroup = values[0]
            else:
                group, subgroup = values[0], ""
            subheader = [text(c) if i and len(text(c)) <= 24 else "" for i, c in enumerate(cells)]
            continue
        if (
            not lines
            and len(unique) > 1
            and (
                all(c.name == "th" for c in cells)
                or len(header) < header_rows
                or "header" in tr.get("class", [])
                or (
                    not header
                    and not group
                    and all(len(v) <= 24 and not re.search(r"\d", v) for v in values)
                )
            )
        ):
            if not header:
                header_rows = max(int(c.get("rowspan", 1)) for c in cells)
            header.append([text(c) for c in cells])
            continue
        if header:
            for i, cell in enumerate(unique):
                labels = dict.fromkeys(
                    row[col]
                    for row in ([subheader] if subheader else header)
                    for col, c in enumerate(cells)
                    if c is cell and row[col]
                )
                if labels and values[i]:
                    values[i] = "、".join(labels) + "：" + values[i]
        line = " | ".join(v for v in values if v)
        lines.append(" · ".join(part for part in (group, subgroup, line) if part))
    if not lines and header:
        raise ValueError("表格只有表头")
    return "\n".join(lines)


def _blocks(body: Tag):
    for br in body.select("br"):
        br.replace_with("\n")
    for table in reversed(body.find_all("table")):
        table.replace_with("\n" + _table(table) + "\n")
    for node in body.select("p, li, div, h1, h2, h3, h4, h5, h6, dt, dd, blockquote"):
        node.insert_before("\n")
        node.insert_after("\n")
    for raw in body.get_text().splitlines():
        line = " ".join(raw.split())
        if line:
            yield line


def _chunks(body: Tag):
    # 编辑器常在 p 和 strong 之间插入字体 span。只认整行加粗的标题。
    headings = {
        text(node)
        for node in body.select("h1,h2,h3,h4,h5,h6,p strong,p b")
        if not node.find_parent("table")
        and len(text(node)) <= 65
        and (node.name not in {"strong", "b"} or text(node.find_parent("p")) == text(node))
    }
    chapter = heading = block = ""
    for line in _blocks(body):
        # 编号小标题可能只是普通段落。把它和下文绑定，跨片段时继承上层标题。
        label = len(line) <= 65 and line.startswith(("（", "(")) and line.endswith(("：", ":"))
        if label or line in headings or re.match(r"^第[一二三四五六七八九十]+章.{1,40}$", line):
            if block:
                yield heading + block
                block = ""
            if label:
                heading = chapter + line + "\n"
            else:
                chapter = heading = line + "\n"
            continue
        if block and len(heading) + len(block) + len(line) + 1 > _TARGET:
            yield heading + block
            block = ""
        # 表格中较长的逻辑行不拆开。其余超长段落优先在自然句末切分。
        limit = (700 if " | " in line else _TARGET) - len(heading)
        while len(line) > limit:
            stop = max(line.rfind(x, 0, limit) for x in "。！？；") + 1
            if not stop:
                stop = limit
            yield heading + line[:stop]
            line = line[stop:].strip()
        block = f"{block}\n{line}" if block else line
    if block:
        yield heading + block


def parse_public(guide: Guide, html: str) -> Document:
    soup = BeautifulSoup(html, "html.parser")
    if soup.select_one('input[type="password" i], meta[http-equiv="refresh" i]'):
        raise ValueError("网页要求认证或跳转")
    for node in soup.select(
        "script, style, iframe, noscript, template, nav, aside, footer, "
        "[hidden], .hidden, [aria-hidden=true], [role=navigation]"
    ):
        node.decompose()
    for node in soup.find_all(style=_HIDDEN):
        node.decompose()
    title = _title(soup)
    if title != (guide.page_title or guide.title):
        raise ValueError("原网页标题不匹配")
    bodies = _bodies(soup, title)
    updated = _updated(bodies[0])
    if guide.updated and (not updated or updated < guide.updated):
        raise ValueError("网页发布日期缺失或早于已收录版本")
    sections = []
    for body in bodies:
        for node in body.select("form, button, input, select, textarea, .breadcrumb, .pager"):
            node.decompose()
        plain = text(body)
        links = sum(len(text(a)) for a in body.select("a"))
        # 有的办事页只有一句职责说明，或由箭头串起的短流程。链接名和裸网址均不算正文。
        prose = " ".join(s for s in body.strings if not s.find_parent("a"))
        prose = re.sub(r"https?://\S+", "", prose).strip()
        minimum = 20 if "。" in prose or "↓" in prose else 35
        if len("".join(prose.split())) < minimum or links > len(plain) * 0.6 or prose == title:
            raise ValueError("缺少可核验的公开正文")
        sections.extend(_chunks(body))
    if not sections or len(sections) > 300:
        raise ValueError("正文为空或异常过长")
    return Document(guide.code, updated, tuple(sections))
