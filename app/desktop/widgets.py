"""桌面端的输入框、欢迎页和对话气泡。所有组件都在 Qt 主线程使用。"""

from collections.abc import Callable
from datetime import UTC, datetime
from math import ceil

from PySide6.QtCore import QSize, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QTextBlockFormat, QTextCursor, QTextDocument
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from app.desktop.schedule import ScheduleCard, parse_schedule
from app.desktop.theme import (
    ACCENT,
    CHAT_FONT_PX,
    DANGER,
    HERE,
    INK,
    MUTED,
    glyph,
    icon,
    label,
    school_badge,
)


def button(name, text, tip, action, *, role="flat", color=INK, size=19):
    btn = QPushButton(icon(name, color), ("  " + text) if text else "")
    btn.setIconSize(QSize(size, size))
    btn.setObjectName(role)
    btn.setToolTip(tip)
    btn.setAccessibleName(text or tip)
    btn.setCursor(Qt.CursorShape.PointingHandCursor)
    btn.clicked.connect(action)
    if not text:
        btn.setFixedSize(34, 34)
    return btn


class Editor(QPlainTextEdit):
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
        self.setToolTip(prompt)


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


class Welcome(QWidget):
    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 17)
        column.setSpacing(0)
        center = Qt.AlignmentFlag.AlignHCenter
        column.addStretch(3)
        art = QSvgWidget(str(HERE / "welcome.svg"))
        art.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        art.setMinimumHeight(76)
        art.setMaximumHeight(120)
        art.renderer().setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        column.addWidget(art, 3)
        column.addSpacing(12)
        self.greeting = label("", 29, bold=True)
        column.addWidget(self.greeting, 0, center)
        column.addSpacing(6)
        self.date = label("", 14, MUTED)
        column.addWidget(self.date, 0, center)

    def showEvent(self, event):
        now = datetime.now()
        period = "上午好" if now.hour < 12 else "下午好" if now.hour < 18 else "晚上好"
        self.greeting.setText(f"{period}，同学")
        self.date.setText(
            f"{now.month} 月 {now.day} 日   ·   星期{'一二三四五六日'[now.weekday()]}"
        )
        super().showEvent(event)


class RichAnswer(QTextBrowser):
    """只用 Qt 的文本排版，模型返回的链接与资源不能发起外部访问。"""

    def __init__(self, text):
        super().__init__()
        self.setObjectName("chatAnswer")
        self.streaming = False
        self.setOpenLinks(False)
        self.setOpenExternalLinks(False)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.document().setDocumentMargin(0)
        self.document().documentLayout().documentSizeChanged.connect(self._resize)
        self.render(text)

    def render(self, text):
        self.streaming = False
        self.document().setMarkdown(
            text,
            QTextDocument.MarkdownFeature.MarkdownDialectGitHub
            | QTextDocument.MarkdownFeature.MarkdownNoHTML,
        )

        # 保留 Markdown 的列表、代码块和表格结构，仅调整段落节奏。
        doc = self.document()
        cursor = QTextCursor(doc)
        cursor.beginEditBlock()
        block = doc.begin()
        while block.isValid():
            cursor.setPosition(block.position())
            fmt = block.blockFormat()
            fmt.setLineHeight(128, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
            if not block.charFormat().fontFixedPitch():
                fmt.setTopMargin(16 if fmt.headingLevel() else 4 if block.textList() else 9)
            fmt.setBottomMargin(0)
            cursor.setBlockFormat(fmt)
            block = block.next()
        cursor.endEditBlock()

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
                painter.fillRect(rect.x() + 1, rect.y() + 2, 2, rect.height() - 4, QColor(ACCENT))

    def _resize(self, size):
        self.setFixedHeight(int(size.height()) + 5)


def avatar(name, size=35):
    image = QSvgWidget(str(HERE / (name + ".svg")))
    image.setFixedSize(size, size)
    return image


def date_chip(when):
    today = when.astimezone()
    period = "上午" if today.hour < 12 else "下午" if today.hour < 18 else "晚间"
    tag = QFrame(objectName="dateChip")
    row = QHBoxLayout(tag)
    row.setContentsMargins(13, 5, 13, 5)
    row.setSpacing(6)
    row.addWidget(glyph("calendar-blank", MUTED, 16))
    row.addWidget(
        label(
            f"{today.month}月{today.day}日 星期{'一二三四五六日'[today.weekday()]}  ·  {period}会话",
            13,
            MUTED,
        )
    )
    return tag


class ReplyRow(QWidget):
    """展示层的时间轴和操作按钮都只引用这一轮的原文。"""

    def __init__(self, text, sender, error=False, *, model=None, question=""):
        super().__init__()
        self.text = text
        self.sender = sender
        self.question = question
        local = sender == "本机" or error
        self.box = QVBoxLayout(self)
        align = 0 if local else 40
        self.box.setContentsMargins(1, 0, align, 0)
        self.box.setSpacing(5)
        head = QHBoxLayout()
        head.setSpacing(9)
        if local:
            head.addWidget(
                glyph("warning-circle" if error else "terminal", DANGER if error else MUTED, 19)
            )
        else:
            head.addWidget(school_badge(31))
        head.addWidget(
            label(sender, 14 if local else CHAT_FONT_PX, MUTED if local else INK, bold=True)
        )
        if not local and model:
            info = label("", 12, MUTED)
            info.setText(info.fontMetrics().elidedText(model, Qt.TextElideMode.ElideRight, 124))
            info.setToolTip(model)
            head.addWidget(info)
        head.addStretch()
        self.actions = []

        def action(name, tip, slot):
            item = button(name, "", tip, slot, color=MUTED, size=17)
            item.setFixedSize(28, 28)
            head.addWidget(item)
            self.actions.append(item)
            item.setEnabled(bool(text))
            return item

        self.copy_button = action("copy", "复制原文", self.copy)
        if not local:
            self.mark = action("bookmark", "标记这条回复，关闭应用后清除", self.mark_reply)
            self.mark.setCheckable(True)
            if question:
                action("arrow-clockwise", "将原问题填入草稿，可修改后再发送", self.reuse)
            action("share-network", "分享这条回复", lambda: self.window().share_text(self.text))
        self.box.addLayout(head)
        self.content = QVBoxLayout()
        self.content.setSpacing(10)
        self.content.setContentsMargins(28 if local else align, 0, 0, 0)
        self.box.addLayout(self.content)
        if local:
            self.body = label(text, 14, DANGER if error else INK)
            self.body.setWordWrap(True)
            self.body.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            self.content.addWidget(self.body)
        else:
            self.body = RichAnswer("")
            self.content.addWidget(self.body)
            if text:
                self.finish(text)

    def reuse(self):
        editor = self.window().editor
        if editor.toPlainText().strip():
            editor.moveCursor(QTextCursor.MoveOperation.End)
            editor.insertPlainText("\n" + self.question)
            editor.setFocus()
        else:
            self.window().compose(self.question)

    def mark_reply(self, checked):
        self.mark.setIcon(
            icon("bookmark-fill" if checked else "bookmark", ACCENT if checked else MUTED)
        )
        self.mark.setToolTip("取消标记" if checked else "标记这条回复，关闭应用后清除")

    def copy(self):
        QApplication.clipboard().setText(self.text)
        self.copy_button.setIcon(icon("check-bold", ACCENT))
        QTimer.singleShot(1400, self, lambda: self.copy_button.setIcon(icon("copy", MUTED)))

    def append(self, delta: str):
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

    def finish(self, text: str):
        self.text = text
        plan = parse_schedule(text)
        if plan:
            self.body.render(plan.before)
            self.body.setVisible(bool(plan.before))
            card = ScheduleCard(plan)
            self.content.addWidget(card)
            if card.tail:
                self.content.addWidget(RichAnswer(card.tail))
        else:
            self.body.render(text)
        for item in self.actions:
            item.setEnabled(True)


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
    bubble.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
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
        self.feed.setContentsMargins(1, 24, 4, 5)
        self.model = None
        self.last_question = ""
        self.day = None
        self.first_date = self.last_date = None
        self.feed.setSpacing(23)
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
            self.feed.insertWidget(1, ReplyRow(turn.answer, "校园助手", question=turn.question))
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

    def add_text(self, text: str, *, sender: str, error=False):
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
            self.last_question = text
            row = question_row(text)
        else:
            row = ReplyRow(text, sender, error, model=self.model, question=self.last_question)
        # 本机通知排在正文前面，保留已经显示出来的回复，不要删掉重播。
        index = self.feed.indexOf(self.live) if self.live else self.feed.count() - 1
        self.feed.insertWidget(index, row)
        if sender == "我":
            self.bottom()

    def receive(self, delta: str):
        if not delta:
            self.discard_preview()
            return
        if self.live is None:
            # Agent Loop 会清除首尾空白。忽略开头的空行，让预览与最终回答对齐。
            delta = delta.lstrip()
            if not delta:
                return
            self.live = ReplyRow("", "校园助手", model=self.model, question=self.last_question)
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

    def finish_answer(self, text: str, on_shown: Callable[[], None]):
        """后台已完成。只继续展示核对过的最终正文，丢弃未显示的原始分片。"""
        if not text.strip():
            self.discard_preview()
            on_shown()
            return
        if self.live is None:
            self.receive(text)
        elif not text.startswith(self.buffer[: self.shown]):
            # 本机修正了已显示的内容，立即替换，避免重复播放或保留错误回执。
            self.live.finish(text)
            self._reset_stream()
            on_shown()
            return
        self.buffer = text
        self.on_shown = on_shown
        remaining = len(text) - self.shown
        if not remaining:
            self.show_all()
            return
        # 固定最后一段的步长，最多再刷新 40 帧。不要在尾部逐渐减速。
        self.final_step = ceil(remaining / 40)
        if not self.flush_timer.isActive():
            self.flush_timer.start()

    def show_all(self):
        if self.on_shown is None:
            return
        complete = self.on_shown
        self.live.finish(self.buffer)
        self._reset_stream()
        complete()
