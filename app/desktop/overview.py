"""今日概览。复用主聊天的输入框与当前草稿。"""

from datetime import datetime

from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLayout,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.desktop.theme import ACCENT, MUTED, CampusArt, glyph, icon, label, tip_text
from app.services import StorageError


class Tile(QPushButton):
    def __init__(self, symbol, title, action):
        super().__init__(objectName="overviewTile")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setFixedHeight(122)
        self.clicked.connect(action)
        column = QVBoxLayout(self)
        column.setContentsMargins(16, 13, 16, 12)
        column.setSpacing(6)
        head = QHBoxLayout()
        head.setSpacing(7)
        mark = glyph(symbol, ACCENT, 17)
        mark.setObjectName("tileMark")
        mark.setFixedSize(28, 28)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        head.addWidget(mark)
        self.title = label(title, 14, bold=True)
        head.addWidget(self.title)
        head.addStretch()
        self.total = label("", 12, ACCENT)
        head.addWidget(self.total)
        head.addWidget(glyph("caret-right", MUTED, 15))
        column.addLayout(head)
        self.rows = []
        for _ in range(2):
            line = QHBoxLayout()
            line.setSpacing(10)
            when = label("", 12, ACCENT)
            text = label("", 13, MUTED)
            text.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
            line.addWidget(when)
            line.addWidget(text, 1)
            column.addLayout(line)
            self.rows.append((when, text))
        self.values = ()
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def populate(self, title, values, total=""):
        self.title.setText(title)
        self.total.setText(total)
        self.values = values
        self.setAccessibleName(f"{title} {total} " + " ".join(t + " " + v for t, v in values))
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
        # 隐藏的欢迎页不应决定聊天页的最小高度。
        column.setSizeConstraint(QLayout.SizeConstraint.SetNoConstraint)
        column.setContentsMargins(0, 0, 0, 6)
        column.setSpacing(14)
        column.addStretch()
        self.banner = QFrame(objectName="morningBanner")
        self.banner.setFixedHeight(162)
        hero = QHBoxLayout(self.banner)
        hero.setContentsMargins(24, 10, 18, 10)
        hero.setSpacing(10)
        intro = QVBoxLayout()
        intro.setSpacing(5)
        intro.addStretch()
        self.date = label("", 13, MUTED)
        intro.addWidget(self.date)
        self.greeting = label("", 25, bold=True)
        self.greeting.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        intro.addWidget(self.greeting)
        self.briefing = QPushButton(
            icon("sun-horizon", "white"), "  每日简报", objectName="primary"
        )
        self.briefing.setIconSize(QSize(18, 18))
        self.briefing.setCursor(Qt.CursorShape.PointingHandCursor)
        self.briefing.clicked.connect(lambda: self.window().briefing.open())
        self.briefing.setToolTip("查看今天值得关注的公文、待办和个人目标")
        self.briefing.hide()
        intro.addSpacing(5)
        intro.addWidget(self.briefing, 0, Qt.AlignmentFlag.AlignLeft)
        intro.addStretch()
        hero.addLayout(intro, 5)
        self.art = CampusArt()
        self.art.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
        hero.addWidget(self.art, 6)
        column.addWidget(self.banner)
        self.cards = QFrame()
        line = QHBoxLayout(self.cards)
        line.setContentsMargins(0, 0, 0, 0)
        line.setSpacing(14)
        self.tasks = Tile("calendar-check", "待办安排", lambda: self.window().show_tasks())
        self.notices = Tile("bell", "校园动态", self.inbox)
        line.addWidget(self.tasks, 1)
        line.addWidget(self.notices, 1)
        column.addWidget(self.cards)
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
        self.hello = f"{period}，{name}"
        summary = f"{now.month} 月 {now.day} 日   ·   星期{'一二三四五六日'[now.weekday()]}"
        self.cards.setVisible(bool(data))
        self.briefing.setVisible(bool(data))
        if data:
            self.recommended = data.recommended
            self.tasks.populate(
                "待办安排",
                data.tasks or (("", "暂时没有待办"), ("", "去「正在做」添加任务")),
                f"今天到期 {data.today_count} 项" if data.today_count else "",
            )
            self.notices.populate(
                "为你推荐" if data.recommended else "校园动态",
                tuple(("·", t) for t in data.headlines)
                or (("", "收件箱暂无公文"), ("", "打开公文通查看最新通知")),
                f"{data.unread} 条未读" if data.unread else "",
            )
        self.date.setText(summary)
        self.fit()

    def fit(self):
        inset = self.window().dock.contentsMargins().left() if hasattr(self.window(), "dock") else 0
        self.layout().setContentsMargins(inset, 0, inset, 6)
        compact = self.height() < 320
        tiny = self.height() < 265 and not self.cards.isHidden()
        self.banner.setFixedHeight(76 if tiny else 136 if compact else 162)
        self.date.setVisible(not tiny)
        self.greeting.setVisible(not tiny)
        self.tasks.setFixedHeight(104 if compact else 122)
        self.notices.setFixedHeight(self.tasks.height())
        if hasattr(self, "hello"):
            width = int((self.width() - 2 * inset - 54) * 5 / 11)
            self.greeting.setText(
                self.greeting.fontMetrics().elidedText(
                    self.hello, Qt.TextElideMode.ElideRight, max(140, width)
                )
            )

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
