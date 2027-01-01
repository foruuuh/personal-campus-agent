"""桌面端的输入框、欢迎页和对话气泡。所有组件都在 Qt 主线程使用。"""

import re
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from functools import partial
from math import ceil
from time import perf_counter

from PySide6.QtCore import QEvent, QMimeData, QPointF, QRectF, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QPainter,
    QPen,
    QPolygonF,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
    QTextFrameFormat,
    QTextLength,
    QTextListFormat,
    QTextTable,
)
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QToolButton,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import Menu, PlainEdit, TextBrowser, append_draft, selectable
from app.desktop.overview import Welcome
from app.desktop.activity import LiveActivity, fade, reply_time
from app.desktop.cards import ReceiptCard, result_cards, TaskToggle
from app.desktop.choices import Followups
from app.desktop.drafts import close_gaps, keep_breaks, polish, segments, tidy
from app.desktop.formula import DISPLAY, OBJECT, SOURCE, FormulaObject
from app.desktop.reply_blocks import NoticeCard, display_markdown, draft_table, task_view
from app.services.contracts import GuidePreview, Result, SportsPreview
from app.desktop.reply_blocks import AnswerTable, ToolDisclosure, guide_footer, reply_blocks
from app.desktop.schedule import ScheduleCard, parse_schedule, scheduled_sport
from app.desktop.theme import (
    ACCENT,
    CHAT_FONT_PX,
    COLORS,
    DANGER,
    HERE,
    INK,
    MUTED,
    glyph,
    icon,
    label,
    tip_text,
)


def button(name, text, tip, action, *, role="flat", color=INK, size=19):
    btn = QPushButton(icon(name, color), ("  " + text) if text else "")
    btn.setIconSize(QSize(size, size))
    btn.setObjectName(role)
    btn.setToolTip(tip_text(tip))
    btn.setAccessibleName(text or tip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.clicked.connect(action)
    if not text:
        btn.setFixedSize(34, 34)
    return btn


class Editor(PlainEdit):
    submit = Signal()
    composing = False

    def __init__(self):
        super().__init__()
        self.setFixedHeight(45)
        self.setToolTip("按 Enter 发送，Shift + Enter 换行")
        self.document().setDocumentMargin(2)
        self.document().documentLayout().documentSizeChanged.connect(self.fit_draft)

    def fit_draft(self):
        # 用排版后的可见行数，也包含长段中文自动换行。给对话保留阅读空间。
        lines = 0
        block = self.document().begin()
        while block.isValid() and lines < 6:
            lines += max(1, block.lineCount())
            block = block.next()
        height = min(6, lines) * self.fontMetrics().lineSpacing() + 7
        self.setFixedHeight(max(45, height))

    def inputMethodEvent(self, event):
        self.composing = bool(event.preeditString())
        super().inputMethodEvent(event)

    def keyPressEvent(self, event):
        if (
            event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
            and not self.composing
            and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self.submit.emit()
            return
        super().keyPressEvent(event)


class Suggestion(QPushButton):
    """点击只填入草稿，用户可以先编辑。"""

    def __init__(self, compose):
        super().__init__()
        self.setObjectName("starter")
        self.setIconSize(QSize(17, 17))
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.clicked.connect(lambda: compose(self.prompt))

    def configure(self, name, title, prompt):
        self.prompt = prompt
        self.setText("  " + title)
        self.setIcon(icon(name, ACCENT))
        self.setAccessibleName(title)
        self.setToolTip(tip_text(prompt))


class Starters(QWidget):
    def __init__(self, compose):
        super().__init__()
        self.local = None
        self.campus = True
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 5, 0, 0)
        row = QHBoxLayout()
        row.setSpacing(9)
        self.buttons = [Suggestion(compose) for _ in range(3)]
        for item in self.buttons:
            row.addWidget(item)
        self.cycle = button(
            "arrows-clockwise", "换一组", "换一组建议", self.swap, color=MUTED, size=15
        )
        row.addWidget(self.cycle)
        row.addStretch()
        column.addLayout(row)
        self.compact = False

    def fit(self, width):
        compact = width < 635
        if self.compact != compact:
            self.compact = compact
            self.populate()

    def set_local(self, local):
        if self.local == local:
            return
        self.local = local
        self.cycle.setVisible(not local)
        self.populate()

    def swap(self):
        self.campus = not self.campus
        self.populate()

    def populate(self):
        if self.local:
            options = [
                ("identification-card", "个人资料", "/profile"),
                ("clock", "学习偏好", "/prefs"),
                ("terminal", "本地命令", "/help"),
            ]
        elif self.campus:
            options = [
                ("check-circle", "本周待办" if self.compact else "帮我排一下本周待办",
                 "帮我看看本周还有哪些待办，按截止时间排一下。"),
                ("bell", "公文速览" if self.compact else "最近有哪些重要公文",
                 "最近有哪些值得关注的公文？帮我简要整理一下。"),
                ("basketball", "查场地" if self.compact else "今天还有哪些场地",
                 "帮我查一下今天还有哪些可预约的运动场地。"),
            ]
        else:
            options = [
                ("calendar-check", "制定学习计划", "帮我制定一周的学习计划。我的目标是"),
                ("book-open", "讲解知识点", "请用一个具体的例子，帮我理解"),
                ("brain", "记录学习偏好", "请记住我的长期学习习惯："),
            ]
        for item, option in zip(self.buttons, options, strict=True):
            item.configure(*option)


_BULLETS = (
    QTextListFormat.Style.ListDisc,
    QTextListFormat.Style.ListCircle,
    QTextListFormat.Style.ListSquare,
)
_LANGUAGES = {
    "": "文本", "text": "文本", "txt": "文本", "plaintext": "文本", "latex": "公式", "tex": "公式",
    "py": "Python", "python": "Python", "js": "JavaScript", "javascript": "JavaScript",
    "ts": "TypeScript", "typescript": "TypeScript", "cpp": "C++", "c++": "C++", "cs": "C#",
    "csharp": "C#", "sh": "Shell", "shell": "Shell", "bash": "Bash", "zsh": "Shell",
    "md": "Markdown", "markdown": "Markdown", "matlab": "MATLAB", "go": "Go",
}  # fmt: skip
_CODE_HEAD = 30


class RichAnswer(TextBrowser):
    """只用 Qt 的文本排版，模型返回的链接与资源不能发起外部访问。"""

    def __init__(self, text, *, line_height=126):
        super().__init__()
        self.setObjectName("chatAnswer")
        self.line_height = line_height
        self.streaming = False
        self.pulse = QTimer(self, interval=65)
        self.phase = 0
        self.copiers = []
        self.pulse.timeout.connect(self.breathe)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.document().setIndentWidth(25)
        self.formulas = FormulaObject(self)
        self.document().documentLayout().registerHandler(OBJECT, self.formulas)
        self.document().documentLayout().documentSizeChanged.connect(self._resize)
        self.render(text)

    def draft(self, text):
        """输出途中就按最终样式排版，光标留在末尾，已有的选区不丢。"""
        cursor = self.textCursor()
        anchor, position = cursor.anchor(), cursor.position()
        selected = cursor.hasSelection()
        pulsing = self.pulse.isActive()
        self.render(text)
        self.streaming = True
        if pulsing or getattr(self.window(), "motion", False):
            self.pulse.start()
        if selected:
            end = self.document().characterCount() - 1
            cursor = self.textCursor()
            cursor.setPosition(min(anchor, end))
            cursor.setPosition(min(position, end), QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)

    def settle(self):
        self.pulse.stop()
        self.streaming = False
        self.viewport().update()

    def breathe(self):
        self.phase = (self.phase + 1) % 20
        self.viewport().update()

    def render(self, text):
        self.pulse.stop()
        self.streaming = False
        self.panels = []
        self.marks = []
        self.inline_code = []
        self.links = []
        text, formulas = polish(text)
        visible, marker = display_markdown(close_gaps(text))
        fence_languages = {}
        self.document().setMarkdown(
            keep_breaks(visible, fence_languages=fence_languages),
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )

        # 保留 Markdown 的列表、代码块和表格结构，仅调整段落节奏。
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        if marker:
            hit = QTextCursor(doc)
            while not (hit := doc.find(marker, hit)).isNull():
                hit.removeSelectedText()
        displayed = set()
        for mark, (source, display) in formulas.items():
            hit = doc.find(mark)
            if hit.isNull():
                continue
            style = hit.charFormat()
            style.setObjectType(OBJECT)
            style.setProperty(SOURCE, source)
            style.setProperty(DISPLAY, display)
            style.setVerticalAlignment(QTextCharFormat.VerticalAlignment.AlignMiddle)
            hit.insertText("\ufffc", style)
            if display:
                displayed.add(hit.blockNumber())
        block = doc.begin()
        first = text.split("\n\n", 1)[0]
        lead = (
            4 < len(first) <= 72
            and "\n" not in first
            and first.startswith("**")
            and first.endswith("**")
            and first.count("**") == 2
        )
        previous = None
        depth = 0
        after_heading = False
        while block.isValid():
            cursor.setPosition(block.position())
            fmt = block.blockFormat()
            code = fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            fence = fmt.stringProperty(QTextFormat.Property.BlockCodeLanguage) if code else None
            if fence in fence_languages:
                fmt.setProperty(QTextFormat.Property.BlockCodeLanguage, fence_languages[fence])
            quote = fmt.intProperty(QTextFormat.Property.BlockQuoteLevel)
            rule = fmt.hasProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
            formula = block.blockNumber() in displayed
            table = cursor.currentTable()
            panel = "code" if code else "quote" if quote else None
            section = (panel, fence) if panel else None
            fmt.setLineHeight(
                122 if code else self.line_height,
                QTextBlockFormat.LineHeightTypes.ProportionalHeight.value,
            )
            # 段距要明显大于行距，列表项之间收紧，标题靠近自己的下文。
            heading = fmt.headingLevel()
            listed = bool(block.textList())
            level = block.textList().format().indent() if listed else 0
            gap = 24 if heading else 9 if after_heading else 14
            if level and depth:
                # 子项贴近所属的上一级，回到上一级时稍微放开。
                gap = 4 if level > depth or level > 1 else 7
            depth, after_heading = level, bool(heading)
            if panel:
                # 只记录块边界。窗口变宽或改变主题时按排版后的实际位置重画。
                if previous == section:
                    kind, start, _ = self.panels[-1]
                    self.panels[-1] = kind, start, block
                    gap = 0 if code else 5
                else:
                    self.panels.append((panel, block, block))
                    gap = 18 + _CODE_HEAD if code else 18
                fmt.setLeftMargin(14 * max(1, quote))
                fmt.setRightMargin(12)
                fmt.setNonBreakableLines(False)
            if previous and previous != section:
                gap += 9
            if rule:
                fmt.clearProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth)
                fmt.setLineHeight(5, QTextBlockFormat.LineHeightTypes.FixedHeight.value)
                self.marks.append(("rule", block))
            if formula:
                fmt.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                fmt.setLineHeight(100, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            fmt.setTopMargin(0 if table or not block.position() else gap)
            fmt.setBottomMargin(0)
            cursor.setBlockFormat(fmt)
            # 控制大标题的字号，保留行内链接和强调格式。代码块使用平台自带的等宽字体。
            if code or heading or (lead and block.position() == 0):
                if code:
                    style = QTextCharFormat()
                    style.setFont(self._monospace())
                    cursor.movePosition(
                        QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor
                    )
                    cursor.mergeCharFormat(style)
                else:
                    # Qt 自带的标题字号跨度过大，只比正文略大，靠粗细和留白分层。
                    self._resize_text(
                        cursor, block, CHAT_FONT_PX + {0: 1, 1: 5, 2: 4, 3: 2}.get(heading, 0)
                    )
            if listed:
                kind = fmt.marker()
                if kind != QTextBlockFormat.MarkerType.NoMarker:
                    done = kind == QTextBlockFormat.MarkerType.Checked
                    self.marks.append(("done" if done else "todo", block))
                elif block.textList().format().style() in _BULLETS:
                    self.marks.append(("dot" if level < 2 else "ring", block))
            if not code:
                fragment = block.begin()
                while not fragment.atEnd():
                    span = fragment.fragment()
                    if span.charFormat().isAnchor():
                        self.links.append((span.position(), span.length()))
                    elif span.charFormat().fontFixedPitch():
                        self.inline_code.append((span.position(), span.length()))
                    fragment += 1
            previous = section
            block = block.next()
        # 圆点和勾选框自己画，大小、间距和颜色才能与待办页一致。
        for kind, item in self.marks:
            if kind != "rule" and (group := item.textList()):
                style = group.format()
                if style.style() in _BULLETS:
                    style.setStyle(QTextListFormat.Style.ListStyleUndefined)
                    group.setFormat(style)
        frame = doc.rootFrame()
        margins = frame.frameFormat()
        leading = self.panels[0][0] if self.panels and self.panels[0][1] == doc.begin() else ""
        margins.setTopMargin(9 + _CODE_HEAD if leading == "code" else 9 if leading else 0)
        margins.setBottomMargin(11 if previous else 0)
        frame.setFrameFormat(margins)
        self.recolor_code()
        cursor.endEditBlock()
        self._sync_copiers()

    def _sync_copiers(self):
        """每个代码块一个复制按钮。输出途中反复重排时复用，不重新创建。"""
        blocks = [(a, b) for kind, a, b in self.panels if kind == "code"]
        while len(self.copiers) < len(blocks):
            item = QToolButton(self.viewport(), objectName="copyCode")
            item.setIcon(icon("copy", MUTED))
            item.setIconSize(QSize(15, 15))
            item.setFixedSize(26, 24)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.setToolTip("复制代码")
            item.setAccessibleName("复制代码")
            item.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            item.clicked.connect(partial(self._copy_code, item))
            self.copiers.append(item)
        layout = self.document().documentLayout()
        for index, item in enumerate(self.copiers):
            item.setVisible(index < len(blocks))
            if index < len(blocks):
                top = layout.blockBoundingRect(blocks[index][0]).top()
                item.move(self.viewport().width() - 32, int(top) - _CODE_HEAD - 4)

    def _copy_code(self, item, *_):
        blocks = [(a, b) for kind, a, b in self.panels if kind == "code"]
        block, last = blocks[self.copiers.index(item)]
        lines = [block.text()]
        while block != last:
            block = block.next()
            lines.append(block.text())
        QApplication.clipboard().setText("\n".join(lines))
        item.setIcon(icon("check-bold", ACCENT))
        item.setToolTip("已复制")

        def restore():
            item.setIcon(icon("copy", MUTED))
            item.setToolTip("复制代码")

        QTimer.singleShot(1400, item, restore)

    @staticmethod
    def _resize_text(cursor, block, size):
        """相对字号的优先级高于像素字号，要逐段去掉后再设置。"""
        spans = []
        fragment = block.begin()
        while not fragment.atEnd():
            spans.append(fragment.fragment())
            fragment += 1
        for position, length, style in [(s.position(), s.length(), s.charFormat()) for s in spans]:
            style.clearProperty(QTextFormat.Property.FontSizeAdjustment)
            style.setProperty(QTextFormat.Property.FontPixelSize, size)
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(style)

    @staticmethod
    def _monospace():
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        fixed.setFamilies(["Menlo", "Cascadia Mono", "Consolas", fixed.family()])
        fixed.setPixelSize(CHAT_FONT_PX - 1)
        return fixed

    def recolor_code(self):
        # Qt 的 Markdown 链接固定为纯蓝，且不随主题变化。
        style = QTextCharFormat()
        style.setForeground(QColor(COLORS["accent"]))
        for start, length in self.links:
            cursor = QTextCursor(self.document())
            cursor.setPosition(start)
            cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.mergeCharFormat(style)
        if self.inline_code:
            style = QTextCharFormat()
            style.setFont(self._monospace())
            style.setBackground(QColor(COLORS["subtle"]))
            style.setForeground(QColor(COLORS["ink"]))
            cursor = QTextCursor(self.document())
            for start, length in self.inline_code:
                cursor.setPosition(start)
                cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
                cursor.mergeCharFormat(style)
        for table in self.document().rootFrame().childFrames():
            if isinstance(table, QTextTable):
                self._style_table(table)
        self.viewport().update()

    @staticmethod
    def _style_table(table):
        """列表里的表格、列数很多的表格留在文档内，外观向独立表格靠拢。"""
        style = table.format()
        style.setBorder(1)
        style.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
        style.setBorderBrush(QColor(COLORS["line"]))
        style.setBorderCollapse(True)
        style.setCellPadding(7)
        style.setCellSpacing(0)
        style.setTopMargin(10)
        style.setWidth(QTextLength(QTextLength.Type.PercentageLength, 100))
        table.setFormat(style)
        for column in range(table.columns()):
            cell = table.cellAt(0, column)
            shade = cell.format()
            shade.setBackground(QColor(COLORS["subtle"]))
            cell.setFormat(shade)

    def createMimeDataFromSelection(self):
        """复制选中的公式时给出 LaTeX 原文，图形本身没有文字。"""
        data = super().createMimeDataFromSelection()
        if "\ufffc" not in data.text():
            return data
        cursor = self.textCursor()
        sources = []
        block = self.document().findBlock(cursor.selectionStart())
        while block.isValid() and block.position() < cursor.selectionEnd():
            part = block.begin()
            while not part.atEnd():
                span = part.fragment()
                if (source := span.charFormat().property(SOURCE)) and (
                    cursor.selectionStart() <= span.position() < cursor.selectionEnd()
                ):
                    mark = "$$" if span.charFormat().property(DISPLAY) else "$"
                    sources.append(mark + source + mark)
                part += 1
            block = block.next()
        remaining = iter(sources)
        plain = QMimeData()
        plain.setText(re.sub("\ufffc", lambda _: next(remaining, ""), data.text()))
        return plain

    def loadResource(self, kind, url):
        return None

    def paintEvent(self, event):
        if self.panels or self.marks:
            with QPainter(self.viewport()) as painter:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                for panel in self.panels:
                    self._paint_panel(painter, *panel)
                for mark in self.marks:
                    self._paint_mark(painter, *mark)
        super().paintEvent(event)
        if self.streaming:
            # 光标不写入文档，选中或复制时不会混进正文。
            cursor = QTextCursor(self.document())
            cursor.movePosition(QTextCursor.MoveOperation.End)
            rect = self.cursorRect(cursor)
            with QPainter(self.viewport()) as painter:
                painter.setOpacity(
                    1.0 - abs(10 - self.phase) * 0.055 if self.pulse.isActive() else 1.0
                )
                painter.fillRect(
                    rect.x() + 1, rect.y() + 2, 2, rect.height() - 4, QColor(COLORS["accent"])
                )

    def _paint_panel(self, painter, kind, first, last):
        layout = self.document().documentLayout()
        top = layout.blockBoundingRect(first).top() - 7
        bottom = layout.blockBoundingRect(last).bottom() + (10 if kind == "code" else 8)
        painter.setPen(Qt.PenStyle.NoPen)
        if kind == "quote":
            # 引用只画一条竖线，和代码块的底色区分开。
            painter.setBrush(QColor(COLORS["brand_line"]))
            painter.drawRoundedRect(QRectF(0, top + 6, 3, bottom - top - 12), 1, 1)
            return
        top -= _CODE_HEAD
        width = self.viewport().width()
        painter.setBrush(QColor(COLORS["subtle"]))
        painter.drawRoundedRect(QRectF(0, top, width, bottom - top), 10, 10)
        name = first.blockFormat().stringProperty(QTextFormat.Property.BlockCodeLanguage).strip()
        name = _LANGUAGES.get(name.lower(), name[:20].capitalize())
        font = self.font()
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(COLORS["muted"]))
        title = QRectF(14, top, width - 60, _CODE_HEAD)
        painter.drawText(title, Qt.AlignmentFlag.AlignVCenter, name)
        painter.setPen(QPen(QColor(COLORS["line"]), 1))
        painter.drawLine(QPointF(0, top + _CODE_HEAD), QPointF(width, top + _CODE_HEAD))

    def _paint_mark(self, painter, kind, block):
        layout = block.layout()
        if not layout.lineCount():
            return
        line = layout.lineAt(0)
        origin = layout.position()
        if kind == "rule":
            y = round(origin.y() + line.y() + line.height() / 2) + 0.5
            painter.setPen(QPen(QColor(COLORS["line"]), 1))
            painter.drawLine(QPointF(0, y), QPointF(self.viewport().width(), y))
            return
        # 汉字的视觉中线在基线以上约 0.36 字高。
        center = QPointF(
            origin.x() + line.x() - 14, origin.y() + line.y() + line.ascent() - CHAT_FONT_PX * 0.36
        )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        if kind == "dot":
            painter.setBrush(QColor(COLORS["muted"]))
            painter.drawEllipse(center, 2.5, 2.5)
        elif kind == "ring":
            painter.setPen(QPen(QColor(COLORS["muted"]), 1.1))
            painter.drawEllipse(center, 2.3, 2.3)
        elif kind == "todo":
            painter.setPen(QPen(QColor(COLORS["control"]), 1.3))
            painter.drawEllipse(center, 7, 7)
        else:
            painter.setBrush(QColor(COLORS["fill"]))
            painter.drawEllipse(center, 7.5, 7.5)
            tick = QPen(QColor(COLORS["inverse"]), 1.6)
            tick.setCapStyle(Qt.PenCapStyle.RoundCap)
            tick.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(tick)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            points = ((-3.2, 0.2), (-1, 2.5), (3.3, -2.2))
            painter.drawPolyline(QPolygonF([center + QPointF(x, y) for x, y in points]))

    def _resize(self, size):
        self.setFixedHeight(ceil(size.height()) + 2)
        self._sync_copiers()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_copiers()


def avatar(name, size=35):
    image = QSvgWidget(str(HERE / (name + ".svg")))
    image.setFixedSize(size, size)
    return image


def date_chip(when):
    stamp = when.astimezone()
    tag = QFrame(objectName="dateChip")
    row = QHBoxLayout(tag)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(12)
    for _ in range(2):
        rule = QFrame(objectName="line")
        rule.setFixedWidth(52)
        row.addWidget(rule)
    caption = label("", 12, "secondary")
    caption.setToolTip(stamp.strftime("%Y-%m-%d %H:%M"))
    row.insertWidget(1, caption)

    def refresh_day():
        now = datetime.now()
        day = f"{stamp.month}月{stamp.day}日"
        if stamp.date() == now.date():
            day = "今天"
            midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time())
            QTimer.singleShot(int((midnight - now).total_seconds() * 1000) + 1000, tag, refresh_day)
        elif stamp.year != now.year:
            day = f"{stamp.year}年{day}"
        caption.setText(f"{day}   {stamp:%H:%M}")

    refresh_day()
    return tag


def _reply_parts(message: str | Result):
    """完整原文用于复制和分享。只按运行时明确给出的分界展示正文与回执。"""
    if isinstance(message, str):
        return message, message, ()
    if message.body is None or not message.receipts:
        return message.answer, message.answer, ()
    return message.answer, message.body, message.receipts


class ReplyRow(QWidget):
    """正文、引用、操作和复制的内容都属于同一轮回答。"""

    def __init__(
        self,
        text,
        sender,
        error=False,
        *,
        model=None,
        question="",
        when=None,
        steps=(),
        lookup=None,
    ):
        super().__init__()
        self.text, display, receipts = _reply_parts(text)
        self.sender = sender
        self.question = question
        self.steps = steps
        self.lookup = lookup
        local = sender == "本机" or error
        self.box = QVBoxLayout(self)
        # 图标按钮自带 6px 内距，正文缩进相同距离，两者左缘对齐。
        align = 28 if local else 6
        self.box.setContentsMargins(0, 0, 0, 0)
        self.box.setSpacing(6)
        if local:
            head = QHBoxLayout()
            head.setSpacing(9)
            head.addWidget(
                glyph("warning-circle" if error else "terminal", DANGER if error else MUTED, 19)
            )
            head.addWidget(label(sender, CHAT_FONT_PX, MUTED, bold=True))
            head.addStretch()
            self.box.addLayout(head)
        else:
            self.setAccessibleName(sender)
        self.content = QVBoxLayout()
        self.content.setSpacing(14)
        self.content.setContentsMargins(align, 0, 0, 0)
        self.box.addLayout(self.content)
        self.historical = False
        self.followups = None
        self.toolbar = QFrame(objectName="replyActions")
        controls = QHBoxLayout(self.toolbar)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)

        def action(name, tip, slot):
            item = QToolButton(objectName="replyAction")
            item.setAutoRaise(True)
            item.setIcon(icon(name, MUTED))
            item.setIconSize(QSize(19, 19))
            item.setFixedSize(30, 30)
            item.setToolTip(tip)
            item.setAccessibleName(tip)
            item.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.clicked.connect(slot)
            item.installEventFilter(self)
            (head if local else controls).addWidget(item)
            return item

        self.copy_button = action("copy", "复制原文", self.copy)
        if not local:
            self.mark = action("bookmark", "标记回复", self.mark_reply)
            self.mark.setAccessibleDescription("关闭应用后清除标记")
            self.mark.setCheckable(True)
            self.mark_reply(False)
            if question:
                action("pencil-simple", "重新编辑问题", self.reuse)
            action("share-network", "分享预览", lambda: self.window().share_text(self.text))
            controls.addSpacing(4)
            controls.addWidget(reply_time(when, model))
        # 操作条只包住图标，留白由外层布局负责，收起时保留相同高度。
        actions = QHBoxLayout()
        actions.setContentsMargins(align - 6, 0, 0, 0)
        actions.addWidget(self.toolbar)
        actions.addStretch()
        self.box.addLayout(actions)
        self.toolbar.setEnabled(False)
        self.toolbar.hide()
        self.disclosure = None
        if not local or error:
            self.sync_steps()
        if local:
            content, _, last = display.rpartition("\n\n")
            footer = guide_footer(last) if content and not error else None
            self.body = label(
                content if footer else display, CHAT_FONT_PX, DANGER if error else INK
            )
            self.body.setWordWrap(True)
            if not display.strip():
                self.body.hide()
            selectable(self.body)
            self.content.addWidget(self.body)
            if footer:
                self.content.addWidget(footer)
            if receipts:
                self.content.addWidget(ReceiptCard(receipts))
            if error:
                # 网络超时或用户停止时保留本轮的公开候选页，绝不展示未核验草稿。
                for step in reversed(self.steps):
                    if isinstance(step.preview, GuidePreview):
                        candidate = step.preview.candidate
                        if candidate and (link := guide_footer(candidate, candidate=True)):
                            self.content.addWidget(link)
                        break
        else:
            self.body = RichAnswer("")
            self.content.addWidget(self.body)
            # 输出途中的分段，第一段始终是 body。
            self.source = ""
            self.pieces = [("text", "", self.body)]
            self.redraw = QTimer(self)
            self.redraw.setSingleShot(True)
            self.redraw.timeout.connect(self.draw_draft)
            if text:
                self.finish(text)

    def archive_controls(self):
        self.historical = True
        if self.followups:
            self.followups.hide()
        self.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        policy = self.toolbar.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.toolbar.setSizePolicy(policy)
        self._sync_actions()

    def _sync_actions(self):
        if self.historical:
            focused = self.hasFocus() or self.toolbar.isAncestorOf(QApplication.focusWidget())
            self.toolbar.setVisible(self.underMouse() or focused)

    def eventFilter(self, item, event):
        if event.type() == QEvent.Type.ToolTip:
            # 固定到按钮下沿，避免光标靠近上沿时提示盖住相邻操作。
            QToolTip.showText(
                item.mapToGlobal(item.rect().bottomLeft()), item.toolTip(), item, item.rect()
            )
            return True
        if self.historical and event.type() == QEvent.Type.FocusOut:
            QTimer.singleShot(0, self, self._sync_actions)
        return super().eventFilter(item, event)

    def enterEvent(self, event):
        if self.historical:
            self.toolbar.show()
        super().enterEvent(event)

    def focusInEvent(self, event):
        if self.historical:
            self.toolbar.show()
        super().focusInEvent(event)

    def focusOutEvent(self, event):
        super().focusOutEvent(event)
        QTimer.singleShot(0, self, self._sync_actions)

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._sync_actions()

    def reuse(self):
        append_draft(self.window(), self.question)

    def add_reply_actions(self, menu, *, include_copy=True):
        if not self.text or not hasattr(self, "mark") or not self.toolbar.isEnabled():
            return
        menu.addSeparator()
        if include_copy:
            menu.item("复制完整回复", "copy-simple", self.copy)
        if self.question:
            menu.item("重新编辑问题", "pencil-simple", self.reuse)
        marked = self.mark.isChecked()
        menu.item(
            "取消标记" if marked else "标记回复",
            "bookmark-fill" if marked else "bookmark",
            self.mark.click,
        )
        menu.item("分享预览…", "share-network", lambda: self.window().share_text(self.text))

    def contextMenuEvent(self, event):
        menu = Menu(self)
        self.add_reply_actions(menu)
        if not menu.isEmpty():
            menu.open_at(event.globalPos())
            event.accept()
        else:
            menu.deleteLater()
            super().contextMenuEvent(event)

    def mark_reply(self, checked):
        self.mark.setIcon(
            icon("bookmark-fill" if checked else "bookmark", ACCENT if checked else MUTED)
        )
        self.mark.setToolTip("取消标记" if checked else "标记回复 · 关闭应用后清除")
        self.mark.setAccessibleName("取消标记" if checked else "标记回复")

    def copy(self):
        QApplication.clipboard().setText(self.text)
        self.copy_button.setIcon(icon("check-bold", ACCENT))
        self.copy_button.setToolTip("已复制")

        def restore():
            self.copy_button.setIcon(icon("copy", MUTED))
            self.copy_button.setToolTip("复制原文")

        QTimer.singleShot(1400, self, restore)

    def append(self, delta: str):
        self.source += delta
        if not self.redraw.isActive():
            self.draw_draft()

    def draw_draft(self):
        """只重排有变化的分段。文字越长间隔越大，排版不会拖慢界面。"""
        if self.source == getattr(self, "drawn", None):
            return
        started = perf_counter()
        self.drawn = self.source
        parts = segments(tidy(self.source))
        if not parts or parts[0][0] != "text":
            parts.insert(0, ("text", ""))
        while len(self.pieces) > len(parts):
            self._drop_piece()
        for index, (kind, raw) in enumerate(parts):
            last = index == len(parts) - 1
            old = self.pieces[index] if index < len(self.pieces) else None
            if old and old[0] == kind == "text":
                view = old[2]
                if old[1] != raw or (last and not view.streaming):
                    view.draft(raw)
                if not last:
                    view.settle()
            elif old and old[:2] == (kind, raw):
                continue
            else:
                while len(self.pieces) > index:
                    self._drop_piece()
                view = draft_table(raw) if kind == "table" else RichAnswer("")
                self.content.addWidget(view)
                if kind == "text":
                    view.draft(raw)
            view.setVisible(bool(raw))
            self.pieces[index:] = [(kind, raw, view), *self.pieces[index + 1 :]]
        self.redraw.start(max(40, int((perf_counter() - started) * 4000)))

    def _drop_piece(self):
        view = self.pieces.pop()[2]
        self.content.removeWidget(view)
        view.hide()
        view.deleteLater()

    def sync_steps(self):
        # 流式文字接替进度面板时就显示摘要，不必等到正文全部输出。
        if not self.steps or (self.disclosure and self.step_count == len(self.steps)):
            return
        if self.disclosure:
            self.content.removeWidget(self.disclosure)
            self.disclosure.hide()
            self.disclosure.deleteLater()
        self.step_count = len(self.steps)
        self.disclosure = ToolDisclosure(self.steps)
        self.content.insertWidget(0, self.disclosure)

    def finish(self, message: str | Result):
        self.text, text, receipts = _reply_parts(message)
        self.sync_steps()
        presentation = message.presentation if isinstance(message, Result) else None
        if presentation is None or any(b.kind == "tasks" for b in presentation.blocks):
            display_steps, tasks = task_view(text, self.steps)
        else:
            display_steps, tasks = self.steps, ()
        plan = parse_schedule(text) if presentation is None else None
        if plan:
            card = ScheduleCard(plan)
            parts = [plan.before, card, card.tail]
        else:
            parts = reply_blocks(text, self.lookup, tasks)
        self.redraw.stop()
        while len(self.pieces) > 1:
            self._drop_piece()
        first = parts.pop(0) if isinstance(parts[0], str) else ""
        self.body.render(first)
        self.body.setVisible(bool(first.strip()))
        sport = None
        # 日程表下的独立运动时段可直达场馆目录。只提供入口，不执行预约。
        if (
            len(parts) >= 2
            and isinstance(parts[-2], AnswerTable)
            and isinstance(parts[-1], str)
            and presentation is None
            and not any(isinstance(e.preview, SportsPreview) for e in self.steps)
        ):
            sport = scheduled_sport(parts[-1])
            if sport:
                note = parts.pop()
        for part in parts:
            if isinstance(part, str):
                if part:
                    self.content.addWidget(RichAnswer(part))
            else:
                self.content.addWidget(part)
        if sport:
            self.sport_note(note, sport)
        for result in result_cards(
            display_steps,
            table=bool(self.findChild(TaskToggle)),
            source=bool(self.findChild(NoticeCard)),
            receipts=receipts,
            presentation=presentation,
        ):
            self.content.addWidget(result)
            fade(result)
        if presentation and presentation.followups and not self.historical:
            self.followups = Followups(presentation.followups)
            self.content.addWidget(self.followups)
        self.toolbar.setEnabled(True)
        self.toolbar.show()

    def sport_note(self, text, sport):
        note = QHBoxLayout()
        note.setContentsMargins(0, 6, 0, 0)
        note.setSpacing(11)
        note.addWidget(
            glyph("barbell" if sport == "健身" else "basketball", MUTED, 23),
            0,
            Qt.AlignmentFlag.AlignTop,
        )
        note.addWidget(RichAnswer(text), 1)
        self.content.addLayout(note)
        name = "健身房" if sport == "健身" else sport
        link = QPushButton(f"查看{name}余量  ↗", objectName="sportShortcut")
        link.setToolTip("打开体育场馆，选择校区、日期和时段")
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.clicked.connect(lambda: self.window().open_sports(sport=sport))
        self.content.addWidget(link, 0, Qt.AlignmentFlag.AlignLeft)


class _LongQuestion(TextBrowser):
    """长链接等连续字符会撑宽 QLabel，用纯文本文档折行，保持原文与选区完整。"""

    def __init__(self, text):
        super().__init__()
        self.setObjectName("question")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._fit)
        self.setPlainText(text)

    def _fit(self, size):
        margins = self.contentsMargins()
        self.setFixedHeight(ceil(size.height()) + margins.top() + margins.bottom())

    # 与普通消息气泡共用 selectable 的复制、全选和重新编辑菜单。
    def text(self):
        return self.toPlainText()

    def selectedText(self):
        return self.textCursor().selection().toPlainText()

    def setSelection(self, start, length):
        cursor = self.textCursor()
        cursor.setPosition(start)
        cursor.setPosition(start + length, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)


def question_row(text):
    row = QWidget()
    row.question = text
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(10)
    bubble = label(text, CHAT_FONT_PX, role="question")
    bubble.setWordWrap(True)
    # QSS 已设置气泡内距，关闭 QLabel 额外的自动缩进以保证换行测量准确。
    bubble.setIndent(0)
    width = max(bubble.fontMetrics().horizontalAdvance(s) for s in text.split("\n"))
    max_width = 560
    if bubble.minimumSizeHint().width() > max_width // 2:
        bubble = _LongQuestion(text)
    bubble.setMaximumWidth(min(max_width, width + 32))
    bubble.setMinimumWidth(0)
    selectable(bubble)
    layout.addStretch(1)
    layout.addWidget(bubble, 6)
    return row


class ChatPage(QStackedWidget):
    """历史记录按页载入，草稿、运行记录和正在生成的内容只留在窗口中。"""

    def __init__(self, session, *, chat_id=None, temporary=False):
        super().__init__()
        self.session = session
        self.chat_id = chat_id
        self.temporary = temporary
        self.oldest_id = None
        self.draft = ""
        self.records = []
        self.live: ReplyRow | None = None
        self.buffer = ""
        self.shown = 0
        self.on_shown: Callable[[], None] | None = None
        self.final_step = 0
        self.flush_timer = QTimer(self)
        self.flush_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.flush_timer.setInterval(24)
        self.flush_timer.timeout.connect(self.flush)
        self.addWidget(Welcome() if chat_id is None else QWidget())
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.pinned = True
        self.inset = 0
        content = QWidget()
        self.feed = QVBoxLayout(content)
        self.feed.setContentsMargins(9, 18, 12, 10)
        self.model = None
        self.last_question = ""
        self.access_card = None
        self.day = None
        self.first_date = self.last_date = None
        self.feed.setSpacing(22)
        self.activity = None
        self.latest = None
        self.steps = []
        self.lookup = getattr(session, "notice_previews", None)
        self.older = QPushButton("查看更早的消息")
        self.older.setObjectName("subtle")
        self.older.hide()
        self.feed.addWidget(self.older, 0, Qt.AlignmentFlag.AlignHCenter)
        self.feed.addStretch(1)
        self.scroll.setWidget(content)
        viewport = self.scroll.viewport()
        self.jump = QToolButton(viewport, objectName="jumpToLatest")
        self.jump.setIcon(icon("arrow-down", MUTED))
        self.jump.setIconSize(QSize(20, 20))
        self.jump.setFixedSize(34, 34)
        self.jump.setCursor(Qt.CursorShape.PointingHandCursor)
        self.jump.setToolTip("回到最新消息")
        self.jump.setAccessibleName(self.jump.toolTip())
        self.jump.clicked.connect(self.bottom)
        self.jump.hide()
        viewport.installEventFilter(self)
        bar = self.scroll.verticalScrollBar()
        bar.valueChanged.connect(self.track_scroll)
        bar.rangeChanged.connect(self.resize_feed)
        self.addWidget(self.scroll)

    def fit(self, inset):
        """正文收窄居中，滚动条仍留在内容区最右侧。"""
        self.inset = inset
        bar = self.scroll.verticalScrollBar()
        # 滚动条出现时会占去一段宽度，从右边距里扣除，气泡仍与输入框对齐。
        taken = bar.sizeHint().width() if bar.maximum() else 0
        self.feed.setContentsMargins(max(3, inset - 3), 18, max(12, inset - taken), 10)

    def prepend(self, turns, more):
        self.setCurrentIndex(1)
        first_load = self.oldest_id is None
        if not first_load:
            anchor = self.feed.itemAt(2).widget()
            offset = anchor.y() - self.scroll.verticalScrollBar().value()
        for turn in reversed(turns):
            stamp = (
                turn.created_at.replace(tzinfo=UTC).astimezone()
                if turn.created_at
                else datetime.now()
            )
            if not self.last_date:
                self.last_date = stamp.date()
            if self.day and self.first_date == stamp.date():
                self.feed.removeWidget(self.day)
                self.day.hide()
                self.day.deleteLater()
            reply = ReplyRow(
                turn.answer, "校园助手", question=turn.question, when=stamp, lookup=self.lookup
            )
            self.feed.insertWidget(1, reply)
            if self.latest is None:
                self.latest = reply
            else:
                reply.archive_controls()
            self.feed.insertWidget(1, question_row(turn.question))
            self.add_day(stamp)
        self.older.setVisible(more)
        if turns:
            self.oldest_id = turns[0].id
        if first_load:
            # 只在第一次打开对话时恢复上下文，向上翻页不能改变下一轮的提问历史。
            if self.chat_id:
                self.session.resume_chat(self.chat_id)
            else:
                self.session.restore_turns(turns)
            QTimer.singleShot(45, self, self.bottom)
        else:
            bar = self.scroll.verticalScrollBar()
            QTimer.singleShot(45, self, lambda: bar.setValue(anchor.y() - offset))

    def bottom(self):
        bar = self.scroll.verticalScrollBar()
        self.pinned = True
        bar.setValue(bar.maximum())

    def track_scroll(self, value):
        self.pinned = self.scroll.verticalScrollBar().maximum() - value <= 12
        self._sync_jump()

    def _sync_jump(self):
        bar = self.scroll.verticalScrollBar()
        self.jump.setVisible(bar.maximum() - bar.value() > self.jump.height() * 2)

    def eventFilter(self, item, event):
        if event.type() == QEvent.Type.Resize and item == self.scroll.viewport():
            self.jump.move(
                (item.width() - self.jump.width()) // 2, item.height() - self.jump.height() - 10
            )
        return super().eventFilter(item, event)

    def resize_feed(self, minimum, maximum):
        # 只有本来就在末尾时才跟随，允许用户在生成期间往上阅读。
        self.fit(self.inset)
        if self.pinned:
            self.scroll.verticalScrollBar().setValue(maximum)
        self._sync_jump()

    def add_day(self, when):
        self.first_date = when.date()
        self.day = date_chip(when)
        self.feed.insertWidget(1, self.day, 0, Qt.AlignmentFlag.AlignHCenter)

    def transcript(self):
        lines = []
        for i in range(self.feed.count()):
            row = self.feed.itemAt(i).widget()
            if isinstance(row, ReplyRow):
                if row is not self.live and row.sender == "校园助手":
                    lines.append("校园助手 · " + row.text)
            elif hasattr(row, "question") and not row.question.lstrip().startswith("/"):
                lines.append("我 · " + row.question)
        return "\n\n".join(lines)

    def add_text(self, text: str | Result, *, sender: str, error=False):
        self.setCurrentIndex(1)
        now = datetime.now()
        if not self.day:
            self.add_day(now)
            self.last_date = now.date()
        elif sender == "我" and self.last_date != now.date():
            self.feed.insertWidget(
                self.feed.count() - 1, date_chip(now), 0, Qt.AlignmentFlag.AlignHCenter
            )
            self.last_date = now.date()
        if sender == "我":
            if self.latest:
                self.latest.archive_controls()
                self.latest = None
            self.last_question = text
            self.steps = []
            row = question_row(text)
        else:
            row = ReplyRow(
                text,
                sender,
                error,
                model=self.model,
                question=self.last_question,
                steps=self.steps,
                lookup=self.lookup,
            )
        # 本机通知排在正文前面，保留已经显示出来的回复，不要删掉重播。
        index = self.feed.indexOf(self.live) if self.live else self.feed.count() - 1
        self.feed.insertWidget(index, row)
        if sender == "我":
            self.bottom()
        elif sender == "校园助手" and not error:
            self.latest = row
        fade(row)

    def progress(self, event=None):
        if self.live is not None:
            return
        if self.activity is None:
            self.activity = LiveActivity()
            self.feed.insertWidget(self.feed.count() - 1, self.activity)
            fade(self.activity)
        self.activity.display(self.steps, event)
        if not event and self.steps and self.steps[-1].tool == "search_campus_guides":
            preview = self.steps[-1].preview
            footer = (
                guide_footer(preview.candidate, candidate=True)
                if isinstance(preview, GuidePreview) and preview.candidate
                else None
            )
            self.activity.show_candidate(footer)

    def clear_progress(self):
        if self.activity is not None:
            self.feed.removeWidget(self.activity)
            self.activity.hide()
            self.activity.deleteLater()
            self.activity = None

    def receive(self, delta: str):
        if not delta:
            self.discard_preview()
            return
        if self.live is None:
            # Agent Loop 会清除首尾空白。忽略开头的空行，让预览与最终回答对齐。
            delta = delta.lstrip()
            if not delta:
                return
            self.clear_progress()
            self.live = ReplyRow(
                "",
                "校园助手",
                model=self.model,
                question=self.last_question,
                steps=self.steps,
                lookup=self.lookup,
            )
            self.feed.insertWidget(self.feed.count() - 1, self.live)
        self.buffer += delta
        if not self.flush_timer.isActive():
            # 首字直接上屏。同一帧里收到的后续分片，由定时器按阅读节奏展示。
            self.flush_timer.start()
            self.flush()

    def flush(self):
        remaining = len(self.buffer) - self.shown
        if not remaining:
            self.flush_timer.stop()
            return
        # 网络可能一次送来整段。积压越多，每帧显示越多，避免长文越等越久。
        step = self.final_step or (1 if not self.shown else 1 + remaining // 32)
        end = min(self.shown + step, len(self.buffer))
        self.live.append(self.buffer[self.shown : end])
        self.shown = end
        if self.on_shown and self.shown == len(self.buffer):
            self.show_all()

    def _reset_stream(self):
        self.flush_timer.stop()
        self.buffer = ""
        self.shown = self.final_step = 0
        self.on_shown = None
        self.live = None

    def discard_preview(self):
        if self.live is not None:
            self.feed.removeWidget(self.live)
            self.live.hide()
            self.live.deleteLater()
        self._reset_stream()

    def finish_answer(self, message: str | Result, on_shown: Callable[[], None]):
        """后台已完成。只继续展示核对过的最终正文，丢弃未显示的原始分片。"""
        _, text, receipts = _reply_parts(message)
        if not text.strip():
            self.discard_preview()
            if receipts:
                self.add_text(message, sender="校园助手")
            on_shown()
            return

        def render():
            self.live.finish(message)
            self.latest = self.live
            self._reset_stream()
            on_shown()

        if self.live is None:
            self.receive(text)
        elif not text.startswith(self.buffer[: self.shown]):
            # 本机修正了已显示的内容，立即替换，避免重复播放或保留错误回执。
            render()
            return
        self.buffer = text
        self.on_shown = render
        remaining = len(text) - self.shown
        if not remaining:
            self.show_all()
            return
        # 固定最后一段的步长，最多再刷新 40 帧。不要在尾部逐渐减速。
        self.final_step = ceil(remaining / 40)
        if not self.flush_timer.isActive():
            self.flush_timer.start()

    def show_all(self):
        if self.on_shown is not None:
            self.on_shown()
