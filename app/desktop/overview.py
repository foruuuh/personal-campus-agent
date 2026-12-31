"""今日概览的问候区和输入框下方的本机摘要。"""

from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.desktop.theme import MUTED, CampusArt, glyph, label, tip_text
from app.services import StorageError


class _Caption(QLabel):
    """按布局实际分配的宽度省略，保留完整的可访问名称。"""

    def __init__(self, role):
        super().__init__(objectName=role)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def display(self, text):
        self.setAccessibleName(text)
        self._fit()

    def _fit(self):
        text = self.accessibleName()
        short = self.fontMetrics().elidedText(
            text, Qt.TextElideMode.ElideRight, self.contentsRect().width()
        )
        self.setText(short)
        self.setToolTip(tip_text(text) if short != text else "")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit()


class Entry(QPushButton):
    """整行是一个操作，文字和图标不各自抢焦点。"""

    def __init__(self, symbol, *, service=False):
        super().__init__(objectName="overviewEntry")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(46)
        row = QHBoxLayout(self)
        row.setContentsMargins(3, 1, 3, 1)
        row.setSpacing(9)
        mark = glyph(symbol, MUTED if service else "control", 18)
        if service:
            mark.setObjectName("tileMark")
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            mark.setFixedSize(20, 30)
        row.addWidget(mark)
        body = QVBoxLayout()
        body.setSpacing(0)
        self.title = _Caption("itemTitle" if service else "overviewItem")
        body.addWidget(self.title)
        self.note = _Caption("overviewNote") if service else label("", role="overviewNote")
        if service:
            body.addWidget(self.note)
        row.addLayout(body, 1)
        if service:
            row.addWidget(glyph("caret-right", MUTED, 14))
        else:
            self.note.setAlignment(Qt.AlignmentFlag.AlignCenter)
            self.note.setContentsMargins(5, 2, 5, 2)
            row.addWidget(self.note, 0, Qt.AlignmentFlag.AlignVCenter)
        self.key = None
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def display(self, title, note, key=None):
        self.key = key
        self.title.display(title)
        if isinstance(self.note, _Caption):
            self.note.display(note)
        else:
            self.note.setText(note)
        self.setAccessibleName(f"{title}  {note}")
        hint = self.accessibleName()
        self.setToolTip(tip_text(hint if isinstance(self.note, _Caption) else f"查看待办详情 · {hint}"))
        tone = {"已逾期": "late", "明天": "soon", "今天": "soon"}.get(note, "")
        if self.note.property("tone") != tone:
            self.note.setProperty("tone", tone)
            self.note.style().unpolish(self.note)
            self.note.style().polish(self.note)
            self.note.updateGeometry()


class Section(QFrame):
    def __init__(self, title, action, callback):
        super().__init__(objectName="todaySection")
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.column = QVBoxLayout(self)
        self.column.setSpacing(1)
        self.column.setContentsMargins(0, 8, 0, 8)
        head = QHBoxLayout()
        head.setContentsMargins(2, 0, 0, 4)
        head.addWidget(label(title, role="overviewTitle"))
        head.addStretch()
        self.link = link = QPushButton(action, objectName="overviewLink")
        link.setCursor(Qt.CursorShape.PointingHandCursor)
        link.clicked.connect(callback)
        head.addWidget(link)
        self.column.addLayout(head)
        self.rows = []

    def add_row(self, symbol, callback, *, service=False):
        item = Entry(symbol, service=service)
        item.divider = QFrame(objectName="line")
        item.divider.setVisible(not self.rows)
        self.column.addWidget(item.divider)
        item.clicked.connect(lambda: callback(item.key))
        self.column.addWidget(item, 1)
        self.rows.append(item)
        return item


class Dashboard(QWidget):
    """只在主聊天的欢迎页和「今天」显示。点击条目才打开相应功能。"""

    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 5, 0, 0)
        column.setSpacing(13)
        self.pending = QFrame(objectName="bookingCheck")
        warning = QHBoxLayout(self.pending)
        warning.setContentsMargins(14, 7, 10, 7)
        warning.addWidget(glyph("warning-circle-fill", "warning", 18))
        self.pending_text = label("", 13, "warning")
        self.pending_text.setWordWrap(True)
        warning.addWidget(self.pending_text, 1)
        self.verify = QPushButton("立即核对", objectName="checkOrder")
        self.verify.setCursor(Qt.CursorShape.PointingHandCursor)
        self.verify.setToolTip("打开体育场馆的「我的预约」")
        self.verify.clicked.connect(lambda: self.window().open_sports(orders=True))
        warning.addWidget(self.verify)
        column.addWidget(self.pending)
        self.pending.hide()
        line = QHBoxLayout()
        line.setSpacing(36)
        self.tasks = Section("待办", "查看全部", lambda: self.window().show_tasks())
        self.tasks.values = ()
        for _ in range(3):
            self.tasks.add_row("circle", lambda key: self.window().show_tasks(selected=key))
        self.empty = label("暂无待办", 13, MUTED)
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.tasks.column.addWidget(self.empty, 1)
        line.addWidget(self.tasks, 1)
        self.services = Section("校园动态", "每日简报", lambda: self.window().briefing.open())
        self.inbox = self.services.add_row("bell", self.open_inbox, service=True)
        self.shuttle = self.services.add_row(
            "bus", lambda _: self.window().open_shuttle(), service=True
        )
        self.sports = self.services.add_row(
            "basketball", lambda _: self.window().open_sports(), service=True
        )
        self.sports.display("体育场馆", "查询余量与预约")
        line.addWidget(self.services, 1)
        column.addLayout(line)
        self.hide()

    def open_inbox(self, unread):
        window = self.window()
        window.open_inbox()
        if unread:
            window.notices.show_unread()

    def display_inbox(self, unread, recommended):
        self.inbox.display(
            f"{unread} 条未读公文" if unread else "公文通",
            f"{recommended} 条可能与你有关" if recommended else "查看收件箱",
            unread,
        )

    def unread_changed(self, count):
        if not self.isVisible() or count == self.inbox.key:
            return
        try:
            self.display_inbox(*self.window().service.notices.overview_counts())
        except StorageError:
            self.display_inbox(count, 0)

    def shuttle_state(self):
        booking = self.window().shuttle.booking
        note = f"提醒已开启 · {booking.trip.origin}" if booking else "查看实时位置"
        self.shuttle.display("荔园小巴", note)

    def populate(self, data):
        self.tasks.values = tuple((t.when, t.title) for t in data.tasks)
        self.empty.setVisible(not data.tasks)
        for i, row in enumerate(self.tasks.rows):
            show = i < len(data.tasks)
            row.divider.setVisible(show and not i)
            row.setVisible(show)
            if show:
                task = data.tasks[i]
                row.display(task.title, task.when, task.key)
        self.display_inbox(data.unread, data.recommended)
        self.shuttle_state()
        try:
            count = self.window().service.sports.bookings.unverified_count()
        except StorageError:
            count = 0
        self.pending.setVisible(bool(count))
        if count:
            self.pending_text.setText(f"{count} 笔场馆预约结果待核对，请勿重复下单。")


class Welcome(QWidget):
    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        column.setContentsMargins(0, 0, 0, 6)
        column.addStretch()
        self.banner = QFrame()
        hero = QHBoxLayout(self.banner)
        hero.setContentsMargins(0, 0, 0, 0)
        hero.setSpacing(12)
        intro = QVBoxLayout()
        intro.setSpacing(5)
        intro.addStretch()
        self.greeting = _Caption("overviewGreeting")
        self.date = _Caption("overviewDate")
        intro.addWidget(self.greeting)
        intro.addWidget(self.date)
        hero.addLayout(intro, 3)
        self.art = CampusArt()
        self.art.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        hero.addWidget(self.art, 2)
        column.addWidget(self.banner)
        self.timer = QTimer(self, interval=60000)
        self.timer.timeout.connect(self.reload)

    @property
    def cards(self):
        return self.window().dashboard

    @property
    def tasks(self):
        return self.cards.tasks

    @property
    def briefing(self):
        return self.cards.services.link

    def reload(self):
        now = datetime.now()
        period = (
            "早上好" if now.hour < 9 else "上午好" if now.hour < 12
            else "下午好" if now.hour < 18 else "晚上好"
        )
        page = getattr(self.window(), "page", None)
        if not hasattr(page, "session") or page.currentWidget() is not self:
            return
        try:
            data = page.session.overview()
        except StorageError:
            data = None
        name = data.name if data and data.name else "同学"
        self.greeting.display(f"{period}，{name}")
        note = f"{now.month} 月 {now.day} 日 周{'一二三四五六日'[now.weekday()]}"
        if data:
            if data.today_count:
                note += f"  ·  今天有 {data.today_count} 项待办到期"
            elif data.tomorrow_count:
                note += f"  ·  明天有 {data.tomorrow_count} 项待办到期"
            self.cards.populate(data)
        self.cards.setVisible(data is not None)
        self.date.display(note)
        self.fit()

    def fit(self):
        inset = self.window().dock.contentsMargins().left() if hasattr(self.window(), "dock") else 0
        self.layout().setContentsMargins(inset, 0, inset, 8)
        self.date.setVisible(self.height() >= 68)
        self.banner.setFixedHeight(min(100, max(0, self.height() - 8)))

    def showEvent(self, event):
        super().showEvent(event)
        self.reload()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()
