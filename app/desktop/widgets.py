"""桌面端的输入框、欢迎页和对话气泡。所有组件都在 Qt 主线程使用。"""

from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from math import ceil

from PySide6.QtCore import QEvent, QSize, Qt, QTimer, Signal
from PySide6.QtGui import (
    QColor,
    QFontDatabase,
    QPainter,
    QTextBlockFormat,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
    QTextFormat,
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
from app.desktop.activity import LiveActivity, fade
from app.desktop.cards import ReceiptCard, result_cards, TaskToggle
from app.desktop.choices import Followups
from app.desktop.reply_blocks import NoticeCard, display_markdown, task_view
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
    school_badge,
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
        column.setContentsMargins(0, 10, 0, 0)
        row = QHBoxLayout()
        row.setSpacing(10)
        row.addStretch()
        self.buttons = [Suggestion(compose) for _ in range(3)]
        for item in self.buttons:
            row.addWidget(item)
        self.cycle = button("arrows-clockwise", "", "换一组建议", self.swap, color=MUTED, size=17)
        row.addWidget(self.cycle)
        row.addStretch()
        column.addLayout(row)
        column.addStretch(1)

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
                ("check-circle", "本周待办", "帮我看看本周还有哪些待办，按截止时间排一下。"),
                ("bell", "公文速览", "最近有哪些值得关注的公文？帮我简要整理一下。"),
                ("basketball", "查场地", "帮我查一下今天还有哪些可预约的运动场地。"),
            ]
        else:
            options = [
                ("calendar-check", "制定学习计划", "帮我制定一周的学习计划。我的目标是"),
                ("book-open", "讲解知识点", "请用一个具体的例子，帮我理解"),
                ("brain", "记录学习偏好", "请记住我的长期学习习惯："),
            ]
        for item, option in zip(self.buttons, options, strict=True):
            item.configure(*option)


class RichAnswer(TextBrowser):
    """只用 Qt 的文本排版，模型返回的链接与资源不能发起外部访问。"""

    def __init__(self, text):
        super().__init__()
        self.setObjectName("chatAnswer")
        self.streaming = False
        self.pulse = QTimer(self, interval=65)
        self.phase = 0
        self.pulse.timeout.connect(self.breathe)
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._resize)
        self.render(text)

    def breathe(self):
        self.phase = (self.phase + 1) % 20
        self.viewport().update()

    def render(self, text):
        self.pulse.stop()
        self.streaming = False
        visible, marker = display_markdown(text)
        self.document().setMarkdown(
            visible,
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
        block = doc.begin()
        first = text.split("\n\n", 1)[0]
        lead = (
            4 < len(first) <= 72
            and "\n" not in first
            and first.startswith("**")
            and first.endswith("**")
            and first.count("**") == 2
        )
        while block.isValid():
            cursor.setPosition(block.position())
            fmt = block.blockFormat()
            code = fmt.hasProperty(QTextFormat.Property.BlockCodeFence)
            fmt.setLineHeight(
                100 if code else 128, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value
            )
            if code:
                fmt.setTopMargin(
                    0
                    if block.previous()
                    .blockFormat()
                    .hasProperty(QTextFormat.Property.BlockCodeFence)
                    else 9
                )
                fmt.setBackground(QColor(COLORS["subtle"]))
                fmt.setTextIndent(10)
            elif not block.charFormat().fontFixedPitch():
                fmt.setTopMargin(15 if fmt.headingLevel() else 4 if block.textList() else 8)
            fmt.setBottomMargin(0)
            cursor.setBlockFormat(fmt)
            # 控制大标题的字号，保留行内链接和强调格式。代码块使用平台自带的等宽字体。
            if code or fmt.headingLevel() or (lead and block.position() == 0):
                style = QTextCharFormat()
                if code:
                    fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
                    fixed.setPixelSize(CHAT_FONT_PX)
                    style.setFont(fixed)
                elif fmt.headingLevel():
                    style.setProperty(QTextFormat.Property.FontSizeAdjustment, 1)
                else:
                    style.setProperty(QTextFormat.Property.FontPixelSize, CHAT_FONT_PX + 2)
                cursor.movePosition(
                    QTextCursor.MoveOperation.EndOfBlock, QTextCursor.MoveMode.KeepAnchor
                )
                cursor.mergeCharFormat(style)
            block = block.next()
        cursor.endEditBlock()

    def recolor_code(self):
        doc = self.document()
        block = doc.begin()
        while block.isValid():
            fmt = block.blockFormat()
            if fmt.hasProperty(QTextFormat.Property.BlockCodeFence):
                fmt.setBackground(QColor(COLORS["subtle"]))
                QTextCursor(block).setBlockFormat(fmt)
            block = block.next()

    def loadResource(self, kind, url):
        return None

    def paintEvent(self, event):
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

    def _resize(self, size):
        self.setFixedHeight(int(size.height()) + 5)


def avatar(name, size=35):
    image = QSvgWidget(str(HERE / (name + ".svg")))
    image.setFixedSize(size, size)
    return image


def date_chip(when):
    stamp = when.astimezone()
    tag = QFrame(objectName="dateChip")
    row = QHBoxLayout(tag)
    row.setContentsMargins(0, 0, 0, 0)
    row.setSpacing(14)
    for _ in range(2):
        rule = QFrame(objectName="line")
        rule.setFixedWidth(80)
        row.addWidget(rule)
    caption = label("", 12, MUTED)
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
        align = 28 if local else 46
        self.box.setContentsMargins(2, 0, 0 if local else 48, 0)
        self.box.setSpacing(4)
        head = QHBoxLayout()
        head.setSpacing(12 if not local else 9)
        if local:
            head.addWidget(
                glyph("warning-circle" if error else "terminal", DANGER if error else MUTED, 19)
            )
        else:
            head.addWidget(school_badge(34))
        head.addWidget(label(sender, CHAT_FONT_PX, MUTED if local else INK, bold=True))
        if not local:
            stamp = when or datetime.now()
            info = label(stamp.strftime("%H:%M"), 12, MUTED)
            info.setToolTip(
                tip_text(stamp.strftime("%Y-%m-%d %H:%M") + (f"  ·  {model}" if model else ""))
            )
            head.addWidget(info)
        head.addStretch()
        self.box.addLayout(head)
        self.content = QVBoxLayout()
        self.content.setSpacing(11)
        self.content.setContentsMargins(align, 0, 0, 0)
        self.box.addLayout(self.content)
        self.historical = False
        self.followups = None
        self.toolbar = QFrame(objectName="replyActions")
        controls = QHBoxLayout(self.toolbar)
        controls.setContentsMargins(3, 3, 3, 3)
        controls.setSpacing(3)

        def action(name, tip, slot):
            item = QToolButton(objectName="replyAction")
            item.setAutoRaise(True)
            item.setIcon(icon(name, MUTED))
            item.setIconSize(QSize(18, 18))
            item.setFixedSize(28, 28)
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
        # 操作条只包住图标，留白由外层布局负责，收起时保留相同高度。
        actions = QHBoxLayout()
        actions.setContentsMargins(align, 4, 0, 0)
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
        if not self.body.streaming and getattr(self.window(), "motion", False):
            self.body.pulse.start()
        self.body.streaming = True
        doc = self.body.document()
        cursor = QTextCursor(doc)
        cursor.movePosition(QTextCursor.MoveOperation.End)
        block = cursor.block()
        cursor.insertText(delta)
        # Markdown 段落间的空行已经有段间距。只折叠空行的高度，保留原始换行符。
        while block.isValid() and block != cursor.block():
            if not block.text():
                block.setVisible(False)
                doc.markContentsDirty(block.position(), block.length())
            block = block.next()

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
            glyph("barbell" if sport == "健身" else "basketball", ACCENT, 23),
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


def question_row(text):
    row = QWidget()
    row.question = text
    layout = QHBoxLayout(row)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(12)
    bubble = label(text, CHAT_FONT_PX, role="question")
    bubble.setWordWrap(True)
    width = max(bubble.fontMetrics().horizontalAdvance(s) for s in text.split("\n"))
    bubble.setMaximumWidth(min(660, width + 39))
    if width <= 418 and "\n" not in text:
        bubble.setFixedHeight(bubble.fontMetrics().height() + 22)
    bubble.setMinimumWidth(0)
    selectable(bubble)
    layout.addStretch(0)
    layout.addWidget(bubble, 1)
    layout.addWidget(avatar("student"), 0, Qt.AlignmentFlag.AlignTop)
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
        bar = self.scroll.verticalScrollBar()
        bar.valueChanged.connect(self.track_scroll)
        bar.rangeChanged.connect(self.resize_feed)
        content = QWidget()
        self.feed = QVBoxLayout(content)
        self.feed.setContentsMargins(9, 19, 12, 4)
        self.model = None
        self.last_question = ""
        self.access_card = None
        self.day = None
        self.first_date = self.last_date = None
        self.feed.setSpacing(18)
        self.activity = None
        self.latest = None
        self.steps = []
        self.lookup = getattr(session, "notice_previews", None)
        self.older = QPushButton("查看更早的消息")
        self.older.setObjectName("subtle")
        self.older.hide()
        self.feed.addWidget(self.older)
        self.feed.addStretch(1)
        self.scroll.setWidget(content)
        self.addWidget(self.scroll)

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

    def resize_feed(self, minimum, maximum):
        # 只有本来就在末尾时才跟随，允许用户在生成期间往上阅读。
        if self.pinned:
            self.scroll.verticalScrollBar().setValue(maximum)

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
