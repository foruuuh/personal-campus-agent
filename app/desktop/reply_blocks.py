"""将独立的 Markdown 块排成桌面组件。原文始终归 ReplyRow 保存。"""

import re
from dataclasses import replace
from datetime import datetime
from functools import partial
from html import escape
from unicodedata import category, east_asian_width

from markdown_it import MarkdownIt
from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QColor, QDesktopServices, QPainter, QPen
from PySide6.QtWidgets import (
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.desktop.drafts import LINE_BREAK, polish
from app.desktop.menus import append_draft, selectable
from app.desktop.cards import TASK_OPERATIONS, TaskToggle
from app.desktop.activity import ToolDisclosure as ToolDisclosure
from app.desktop.theme import (
    ACCENT,
    CHAT_FONT_PX,
    COLORS,
    INK,
    MUTED,
    glyph,
    label,
    tint_links,
    tip_text,
)
from app.services import StorageError
from app.services.contracts import (
    TASK_COLUMNS,
    TaskPreview,
    ViewSnapshot,
    linked_guides,
    parse_markdown,
)

_LINK = re.compile(r"https://\S+")
_ALIGN = Qt.AlignmentFlag


def _mark_boundary(state, silent):
    """让 markdown-it 跳过代码、转义符和链接地址，只记录普通行内强调符的边界。"""
    i, raw = state.pos, state.src
    if silent or not i or not raw.startswith("**", i) or i + 2 >= len(raw):
        return False
    if raw != state.env["source"]:
        return False  # 图片替代文本等嵌套片段有独立偏移
    for side, outside in ((i - 1, i + 2), (i + 2, i - 1)):
        if (
            category(raw[side]).startswith("P")
            and raw[side] != "*"
            and raw[outside].isalnum()
            and any(east_asian_width(raw[j]) in ("W", "F") for j in (side, outside))
        ):
            state.env["edges"].add(i if side < i else i + 2)
    return False  # 仍由标准解析器消费标记


_INLINE = MarkdownIt("commonmark", {"html": False})
_INLINE.inline.ruler.before("emphasis", "cjk_boundary", _mark_boundary)


def display_markdown(text):
    """兼容「**理由：**你」等无空格边界，解析后移去临时分隔符，复制不带隐形字符。"""
    if "**" not in text:
        return text, ""
    marker = "\u2060"
    while marker in text:
        marker += "\u2060"
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    spans = {n.map for n in parse_markdown(text).walk() if n.type == "inline" and n.map}
    for start, end in spans:
        raw = "\n".join(lines[start:end])
        if "**" not in raw:
            continue
        edges = set()
        _INLINE.parseInline(raw, {"source": raw, "edges": edges})
        if edges:
            visible = "".join((marker if i in edges else "") + c for i, c in enumerate(raw))
            lines[start:end] = visible.split("\n")
    visible = "\n".join(lines)
    return visible, marker if visible != text else ""


def _text(text, *, bold=False, color=INK, size=CHAT_FONT_PX):
    item = label(text, size, color, bold=bold)
    selectable(item)
    item.setWordWrap(True)
    item.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return item


def task_view(text, steps):
    """让表格勾选与下方卡片共用和后续序号操作相同的版本引用，不改变工具原始事件。"""
    batches, by_ref = [], {}
    latest = None
    for i in range(len(steps) - 1, -1, -1):
        event = steps[i]
        if event.tool not in TASK_OPERATIONS:
            continue
        if event.tool != "list_tasks" or not isinstance(event.preview, TaskPreview):
            break
        if latest is None:
            latest = i
        batch = []
        for item in event.preview.items:
            ref = item.key, item.version
            by_ref[ref] = item
            batch.append((ref, item.title))
        batches.append(batch)
    if latest is None:
        return steps, ()
    # 单次查询的独立卡片自行截取可见行，多次查询只按展示的表格或列表定位。
    view = ViewSnapshot.bind_queries(text, batches, preview_limit=len(by_ref))
    ordered = tuple(by_ref[ref] for ref in view.items)
    rendered = list(steps)
    rendered[latest] = replace(steps[latest], preview=TaskPreview(ordered))
    return rendered, ordered


def _cell(nodes):
    """单元格的纯文字与带格式的写法。链接只显示名称，与正文一致，不发起访问。"""
    plain, rich = "", ""
    for node in nodes:
        inner, markup = _cell(node.children)
        if node.type == "text":
            inner, markup = node.content, escape(node.content)
        elif node.type in ("softbreak", "hardbreak"):
            inner = markup = " "
        elif node.type == "code_inline":
            inner = node.content
            markup = f"<code>{escape(inner)}</code>"
        elif node.type == "strong":
            markup = f"<b>{markup}</b>"
        elif node.type == "em":
            markup = f"<i>{markup}</i>"
        elif node.type == "link":
            markup = f"<a>{markup}</a>"
        plain += inner
        rich += markup
    return plain, rich


class Formulas(str):
    """带公式的单元格原文。"""


def answer_table(raw, tasks=()):
    """所有表格用同一种样式。列数或行数过多时返回 None，按文档内的表格显示。"""
    polished, formulas = polish(raw)
    visible, marker = display_markdown(polished)
    nodes = [n for n in parse_markdown(visible).children if n.type == "table"]
    if len(nodes) != 1 or len(nodes[0].children) != 2:
        return None
    rows, markups = [], []
    for row in (row for group in nodes[0].children for row in group.children):
        cells, rich = [], []
        for cell in row.children:
            children = [c for c in cell.children[0].children if c.type != "text" or c.content]
            plain, markup = _cell(children)
            if marker:
                plain, markup = plain.replace(marker, ""), markup.replace(marker, "")
            source = cell.children[0].content
            if any(mark in source for mark in formulas):
                # 含公式的单元格交给正文组件排版。
                for mark, (latex, _) in formulas.items():
                    source = source.replace(mark, f"\\({latex}\\)")
                    plain = plain.replace(mark, latex)
                if marker:
                    source = source.replace(marker, "")
                cells.append((plain, False))
                rich.append(Formulas(source))
                continue
            bold = len(children) == 1 and children[0].type == "strong"
            simple = markup in (escape(plain), f"<b>{escape(plain)}</b>")
            cells.append((plain.replace(LINE_BREAK, "\n").strip(), bold))
            rich.append("" if simple else markup.replace(LINE_BREAK, "<br>"))
        rows.append(cells)
        markups.append(rich)
    if not 2 <= len(rows[0]) <= 6 or len(rows) > 41:
        return None
    return AnswerTable(rows, tasks, markups)


def _span(text):
    return sum(2 if east_asian_width(c) in ("W", "F") else 1 for c in text)


class AnswerTable(QFrame):
    def __init__(self, rows, tasks=(), markups=()):
        super().__init__(objectName="answerTable")
        grid = QGridLayout(self)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(0)
        headers = [text for text, _ in rows[0]]
        planned = any(title in TASK_COLUMNS for title in headers)
        for j, title in enumerate(headers):
            if title in ("#", "序号") and all(len(row[j][0]) <= 3 for row in rows):
                grid.setColumnMinimumWidth(j, 54)
            else:
                # 列宽按内容分配，短列不占地方，长列也不会独占整行。
                longest = max(_span(part) for row in rows for part in row[j][0].split("\n"))
                units = min(max(longest, 8), 30)
                if planned:
                    units = 1 if title == "优先级" else 3 if title in TASK_COLUMNS else 2
                grid.setColumnStretch(j, units)
        for i, row in enumerate(rows):
            if i > 1:
                grid.addWidget(QFrame(objectName="line"), 2 * i - 1, 0, 1, len(headers))
            if not i:
                grid.addWidget(QFrame(objectName="answerHeader"), 0, 0, 1, len(headers))
            for j, (value, bold) in enumerate(row):
                cell = QHBoxLayout()
                cell.setContentsMargins(
                    14 if not j else 9, 8, 12 if j == len(headers) - 1 else 5, 8
                )
                cell.setSpacing(6)
                title = headers[j]
                if not i:
                    cell.addWidget(_text(value, bold=True, color=MUTED, size=13))
                elif title == "优先级" and value in ("高", "中", "低"):
                    role = {"高": "priorityHigh", "中": "priorityMedium", "低": "priorityLow"}[
                        value
                    ]
                    pill = label("●  " + value, 12, bold=True, role=role)
                    pill.setAccessibleName("优先级" + value)
                    cell.addWidget(pill, 0, _ALIGN.AlignLeft | _ALIGN.AlignVCenter)
                else:
                    if title in TASK_COLUMNS and i <= len(tasks) and tasks[i - 1].title == value:
                        cell.addWidget(TaskToggle(tasks[i - 1]))
                    strong = bold or "时段" in title or title == "时间"
                    if markups and isinstance(markups[i][j], Formulas):
                        from app.desktop.widgets import RichAnswer

                        cell.addWidget(RichAnswer(markups[i][j], line_height=100), 1)
                        grid.addLayout(cell, 2 * i, j)
                        continue
                    text = _text(value, bold=strong, size=CHAT_FONT_PX - 1)
                    if markups and markups[i][j]:
                        text.setTextFormat(Qt.TextFormat.RichText)
                        tint_links(text, markups[i][j])
                    cell.addWidget(text, 1)
                grid.addLayout(cell, 2 * i, j)
            grid.setRowMinimumHeight(2 * i, 35 if not i else 41)


def draft_table(raw):
    """输出途中的表格与最终回答用同一个组件。"""
    if table := answer_table(raw):
        return table
    view = label(raw, 13, MUTED)
    view.setWordWrap(True)
    return view


def _event_time(raw):
    """从明确的活动日期取星期。发布日期不能作为活动时间。"""
    if not raw:
        return "", ""
    m = re.fullmatch(r"(\d{4})[-/年](\d{1,2})[-/月](\d{1,2})日?(?:[ T]+(.+))?", raw.strip())
    if not m:
        return "", raw
    try:
        day = datetime(*map(int, m.groups()[:3]))
    except ValueError:
        return "", raw
    when = re.sub(r"(\b\d{1,2}:\d{2}):00\b", r"\1", m[4] or "")
    return "周" + "一二三四五六日"[day.weekday()], when or day.strftime("%m/%d")


class EventDay(QWidget):
    def __init__(self, weekday, raw):
        super().__init__()
        self.setFixedSize(58, 52)
        self.setToolTip(raw)
        self.setAccessibleName(raw)
        tag = label(weekday, 15, ACCENT, bold=True)
        tag.setAlignment(_ALIGN.AlignCenter)
        tag.setParent(self)
        tag.setGeometry(0, 19, 58, 30)

    def paintEvent(self, event):
        with QPainter(self) as painter:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QColor(COLORS["focus"]))
            painter.setBrush(QColor(COLORS["surface"]))
            painter.drawRoundedRect(1, 6, 56, 43, 6, 6)
            painter.setBrush(QColor(COLORS["selection"]))
            painter.drawRoundedRect(1, 6, 56, 12, 5, 5)
            painter.fillRect(2, 12, 55, 6, QColor(COLORS["selection"]))
            painter.drawLine(1, 18, 57, 18)
            painter.setPen(
                QPen(QColor(COLORS["muted"]), 2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
            )
            for x in (15, 43):
                painter.drawLine(x, 3, x, 11)


class NoticeCard(QFrame):
    def __init__(self, item, number=""):
        super().__init__(objectName="noticeSource")
        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 12, 12, 12)
        layout.setSpacing(13)
        weekday, time = _event_time(item.event_time)
        if weekday:
            layout.addWidget(EventDay(weekday, item.event_time))
        else:
            layout.addWidget(glyph("article", ACCENT, 28))
        rule = QFrame(objectName="divider")
        rule.setFixedHeight(42)
        layout.addWidget(rule)
        body = QVBoxLayout()
        body.setSpacing(6)
        body.addWidget(_text(number + item.title, bold=True))
        meta = QHBoxLayout()
        meta.setSpacing(6)
        if time:
            meta.addWidget(glyph("clock", size=15))
            stamp = _text(time, color=MUTED, size=13)
            stamp.setToolTip(item.event_time)
            stamp.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)
            meta.addWidget(stamp)
            meta.addSpacing(6)
        if item.location:
            meta.addWidget(glyph("map-pin", size=15))
            meta.addWidget(_text(item.location, color=MUTED, size=13), 1)
        elif not time:
            info = "  ·  ".join(filter(None, [item.category, str(item.listed_on or "")]))
            meta.addWidget(_text(info, color=MUTED, size=13), 1)
        else:
            meta.addStretch()
        body.addLayout(meta)
        layout.addLayout(body, 1)
        link = QPushButton("查看原文  ↗", objectName="sourceLink")
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.setToolTip(tip_text(item.url))
        link.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(item.url)))
        layout.addWidget(link)
        self.rule = rule
        self.link = link

    def resizeEvent(self, event):
        super().resizeEvent(event)
        compact = self.width() < 525
        self.rule.setVisible(not compact)
        self.link.setText("原文 ↗" if compact else "查看原文  ↗")
        self.layout().setSpacing(9 if compact else 16)


def _source(raw, items):
    # 只接受本机收件箱里的同一条记录。用模型文本拼出的任意 URL 不会成为跳转按钮。
    url = raw.rsplit(maxsplit=1)[-1]
    item = items.get(url)
    if not item:
        return None
    title = " · ".join(x for x in (item.title, item.event_time, item.location) if x)
    if raw in (f"原文 · {title} {url}", f"原文 · {item.title} {url}"):
        return NoticeCard(item)
    number = re.match(r"\d+\. ", raw)
    meta = " · ".join(
        filter(None, (item.category, str(item.listed_on or ""), item.event_time, item.location))
    )
    if number and raw == f"{number[0]}{item.title}\n   {meta}\n   {url}":
        return NoticeCard(item, number[0])
    return None


_PAPER = re.compile(r"https://arxiv\.org/(?:abs|pdf)/([\w.\-/]+?)(?:\.pdf)?")


def _paper(item):
    """列表项以 arXiv 链接开头时取出标题、出处和简介，其他写法保持原样。"""
    if any(child.type != "paragraph" for child in item.children):
        return None
    parts = [node for child in item.children for node in child.children[0].children]
    parts = [node for node in parts if node.type != "text" or node.content.strip()]
    if parts and parts[0].type == "strong" and len(parts[0].children) == 1:
        parts[0] = parts[0].children[0]
    if not parts or parts[0].type != "link":
        return None
    url = _PAPER.fullmatch(str(parts[0].attrs.get("href", "")))
    title = _plain(parts[:1]).strip()
    if not url or not title:
        return None
    note = " ".join(_plain(parts[1:]).split()).lstrip("：:—–-· ")
    source = re.match(r"[（(]([^（）()]{1,80})[）)]\s*[：:—–-]*\s*", note)
    if source:
        note = note[source.end() :]
    return url[1], title, source[1] if source else "", note


def _plain(nodes):
    return "".join(
        " " if n.type in ("softbreak", "hardbreak") else n.content or _plain(n.children)
        for n in nodes
    )


class PaperList(QWidget):
    """论文按行排列，用细线分隔。链接只由 arXiv 编号拼出。"""

    def __init__(self, papers):
        super().__init__(objectName="paperList")
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        for index, (key, title, source, note) in enumerate(papers):
            if index:
                column.addWidget(QFrame(objectName="line"))
            row = QHBoxLayout()
            row.setContentsMargins(0, 12, 0, 12)
            row.setSpacing(18)
            words = QVBoxLayout()
            words.setSpacing(4)
            words.addWidget(_text(title, bold=True))
            if note:
                words.addWidget(_text(note, size=CHAT_FONT_PX - 1))
            if source:
                words.addWidget(_text(source, color=MUTED, size=12))
            row.addLayout(words, 1)
            for text, tip, run in (
                ("读摘要", "把问题填入输入框，由你发送", partial(self.ask, title, key)),
                ("打开原文", f"https://arxiv.org/abs/{key}", partial(self.open, key)),
            ):
                link = QPushButton(text, objectName="paperLink")
                link.setCursor(Qt.CursorShape.PointingHandCursor)
                link.setToolTip(tip)
                link.setAccessibleName(f"{text}：{title}")
                link.clicked.connect(run)
                row.addWidget(link, 0, _ALIGN.AlignTop)
            column.addLayout(row)

    def ask(self, title, key, *_):
        append_draft(self.window(), f"讲讲《{title}》的摘要（arXiv:{key}）")

    def open(self, key, *_):
        QDesktopServices.openUrl(QUrl(f"https://arxiv.org/abs/{key}"))


def guide_footer(raw, *, candidate=False):
    guides = linked_guides(raw)
    if not guides:
        return None
    row = QWidget(objectName="guideSources")
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 2, 0, 2)
    layout.setSpacing(8)
    layout.addWidget(glyph("book-open", ACCENT, 18), 0, _ALIGN.AlignTop)
    if candidate:
        layout.addWidget(label("候选资料", 13, MUTED), 0, _ALIGN.AlignTop)
    links = label("", size=13, color=MUTED)
    links.setTextFormat(Qt.TextFormat.RichText)
    links.setWordWrap(True)
    links.setTextInteractionFlags(
        Qt.TextInteractionFlag.LinksAccessibleByMouse
        | Qt.TextInteractionFlag.LinksAccessibleByKeyboard
    )

    def citation(guide):
        note = "（入口）" if guide.kind == "entry" else ""
        return (
            f"{escape(guide.publisher)}　"
            f'<a href="{escape(guide.url)}">{escape(guide.title)}{note} ↗</a>'
        )

    tint_links(links, "<br>".join(map(citation, guides)))
    links.linkActivated.connect(
        lambda url: QDesktopServices.openUrl(QUrl(url))
        if any(g.url == url for g in guides)
        else None
    )
    layout.addWidget(links, 1)
    return row


def reply_blocks(text, lookup=None, tasks=()):
    """用解析器的源行号分段。引用和代码保留在同一文档，便于连续选中复制。"""
    if not any(k in text for k in ("|", "https://")):
        return [text]
    items = {}
    if lookup and "https://" in text:
        try:
            items = {i.url: i for i in lookup(_LINK.findall(text))}
        except (StorageError, ValueError):
            pass
    visible, marker = display_markdown(text)
    root = parse_markdown(visible)
    if marker:
        for node in root.walk():
            if node.type == "text" and marker in node.content:
                node.token.content = node.content.replace(marker, "")
    lines = text.split("\n")
    parts = []
    cursor = 0
    for node in root.children:
        nodes = node.children if node.type == "ordered_list" and items else (node,)
        for child in nodes:
            start, end = child.map
            raw = "\n".join(lines[start:end]).rstrip()
            component = None
            if child.type in ("bullet_list", "ordered_list"):
                papers = [_paper(item) for item in child.children]
                if all(papers):
                    component = PaperList(papers)
            elif child.type == "table":
                component = answer_table(raw, tasks)
            elif child.type == "paragraph" and (footer := guide_footer(raw)):
                component = footer
            elif items and child.type in ("paragraph", "list_item"):
                component = _source(raw, items)
            if component is None:
                continue
            if before := "\n".join(lines[cursor:start]).strip("\n"):
                parts.append(before)
            parts.append(component)
            cursor = end
    if tail := "\n".join(lines[cursor:]).strip("\n"):
        parts.append(tail)
    return parts or [text]
