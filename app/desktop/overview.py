"""今日概览。复用主聊天的输入框与当前草稿。"""

from datetime import datetime

from PySide6.QtCore import Qt, QTimer
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import QFrame, QHBoxLayout, QPushButton, QSizePolicy, QVBoxLayout, QWidget

from app.desktop.theme import ACCENT, HERE, MUTED, glyph, label, tip_text
from app.services import StorageError


class Tile(QPushButton):
    def __init__(self, symbol, title, action):
        super().__init__(objectName="overviewTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(115)
        self.clicked.connect(action)
        column = QVBoxLayout(self)
        column.setContentsMargins(16, 13, 16, 12)
        column.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(7)
        head.addWidget(glyph(symbol, ACCENT, 18))
        self.title = label(title, 14, bold=True)
        head.addWidget(self.title)
        head.addStretch()
        head.addWidget(glyph("caret-right", MUTED, 15))
        column.addLayout(head)
        self.rows = []
        for _ in range(2):
            line = QHBoxLayout()
            line.setSpacing(10)
            when = label("", 12, ACCENT)
            text = label("", 13)
            text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            line.addWidget(when)
            line.addWidget(text, 1)
            column.addLayout(line)
            self.rows.append((when, text))
        self.values = ()
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def populate(self, title, values):
        self.title.setText(title)
        self.values = values
        self.setAccessibleName(title + " " + " ".join(t + " " + v for t, v in values))
        self.fit()

    def fit(self):
        for index, (stamp, body) in enumerate(self.rows):
            when, text = self.values[index] if index < len(self.values) else ("", "")
            stamp.setVisible(bool(when))
            stamp.setText(when)
            room = self.width() - 38 - (stamp.sizeHint().width() + 10 if when else 0)
            body.setText(
                body.fontMetrics().elidedText(text, Qt.TextElideMode.ElideRight, max(20, room))
            )
        self.setToolTip(tip_text("\n".join((t + " " + v).strip() for t, v in self.values)))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit()


class Welcome(QWidget):
    def __init__(self):
        super().__init__()
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 14)
        column.setSpacing(6)
        center = Qt.AlignmentFlag.AlignHCenter
        column.addStretch(3)
        self.art = QSvgWidget(str(HERE / "welcome.svg"))
        self.art.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.art.setMaximumHeight(110)
        self.art.renderer().setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        column.addWidget(self.art, 4)
        self.greeting = label("", 26, bold=True)
        column.addWidget(self.greeting, 0, center)
        self.date = label("", 13, MUTED)
        column.addWidget(self.date, 0, center)
        self.cards = QFrame()
        self.cards.setMaximumWidth(790)
        line = QHBoxLayout(self.cards)
        line.setContentsMargins(0, 16, 0, 0)
        line.setSpacing(14)
        self.tasks = Tile("calendar-check", "待办安排", lambda: self.window().show_tasks())
        self.notices = Tile("bell", "校园动态", self.inbox)
        line.addWidget(self.tasks, 1)
        line.addWidget(self.notices, 1)
        center_row = QHBoxLayout()
        center_row.addStretch(1)
        center_row.addWidget(self.cards, 60)
        center_row.addStretch(1)
        column.addLayout(center_row)
        self.cards.hide()
        self.recommended = False
        self.timer = QTimer(self, interval=60000)
        self.timer.timeout.connect(self.reload)

    def inbox(self):
        if self.recommended:
            self.window().open_alert()
        else:
            self.window().open_inbox()

    def reload(self):
        now = datetime.now()
        period = (
            "早上好"
            if now.hour < 9
            else "上午好"
            if now.hour < 12
            else "下午好"
            if now.hour < 18
            else "晚上好"
        )
        page = getattr(self.window(), "page", None)
        try:
            data = page.session.overview() if hasattr(page, "session") else None
        except StorageError:
            data = None
        name = data.name if data and data.name else "同学"
        title = self.greeting.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 215)
        self.greeting.setText(f"{period}，{title}")
        summary = f"{now.month} 月 {now.day} 日   ·   星期{'一二三四五六日'[now.weekday()]}"
        self.cards.setVisible(bool(data))
        if data:
            self.recommended = data.recommended
            if data.today_count:
                summary += f"    今天有 {data.today_count} 项待办到期"
            if data.unread:
                summary += f"    {data.unread} 条未读公文"
            self.tasks.populate(
                "待办安排", data.tasks or (("", "暂时没有待办"), ("", "打开「正在做」添加任务"))
            )
            self.notices.populate(
                "为你推荐" if data.recommended else "校园动态",
                tuple(("·", t) for t in data.headlines)
                or (("", "收件箱暂无公文"), ("", "打开公文通查看最新通知")),
            )
        self.date.setText(summary)
        self.fit()

    def fit(self):
        self.art.setVisible(self.cards.isHidden() or self.height() > 325)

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
