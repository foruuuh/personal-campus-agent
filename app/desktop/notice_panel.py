"""公文通侧栏。界面只读本地列表，认证、联网和系统凭据存储操作在后台串行执行。"""

from datetime import date, datetime
from html import escape
from time import monotonic

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import LineEdit, Menu, TextBrowser
from app.desktop.dialogs import Panel
from app.desktop.theme import ACCENT, DANGER, INK, MUTED, glyph, icon, label, tint, tip_text
from app.desktop.theme import COLORS as THEME
from app.desktop.widgets import button
from app.services import CampusSystem
from app.services.contracts import (
    INTERVALS,
    BoardError,
    InboxItem,
    InboxOptions,
    NoticeDetail,
    StorageError,
    SyncResult,
)
from app.services.contracts import NOTICE_CATEGORIES as CATEGORIES
from app.services.notices import NoticeKind, NoticeRequest, NoticeService

PAGE_SIZE = 15
OPEN_REFRESH_SECONDS = 60
COLORS = {
    "教务教学": (THEME["reverse"], THEME["subtle"]),
    "科研动态": (ACCENT, THEME["soft"]),
    "党务行政": (MUTED, THEME["subtle"]),
    "学生工作": (THEME["warning"], THEME["guide"]),
    "学术讲座": (ACCENT, THEME["soft"]),
    "校园生活": (THEME["favorite"], THEME["guide"]),
}


def chip(text, fg=MUTED, bg=THEME["subtle"]):
    badge = label(text, 12, fg, bold=True)
    badge.setFixedHeight(23)
    tint(badge, fg, bg, "border-radius:7px;padding:3px 6px;")
    return badge


def listing_date(day):
    if day is None:
        return "日期未标明"
    today = date.today()
    if day == today:
        return "今天"
    if (today - day).days == 1:
        return "昨天"
    return day.strftime("%m 月 %d 日" if day.year == today.year else "%Y-%m-%d")


class NoticeRow(QPushButton):
    """整行可点，信封按钮单独修改已读状态。"""

    def __init__(self, item: InboxItem, panel):
        super().__init__()
        self.setObjectName("noticeRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAccessibleName(("已读 " if item.is_read else "未读 ") + item.title)
        self.clicked.connect(lambda: panel.open_item(item))
        column = QVBoxLayout(self)
        column.setContentsMargins(8, 9, 5, 13)
        column.setSpacing(6)
        meta = QHBoxLayout()
        meta.setSpacing(7)
        meta.addWidget(chip(item.category, *COLORS[item.category]))
        if item.cached:
            cached = glyph("cloud-check", MUTED, 16)
            cached.setToolTip("正文已缓存，可离线阅读")
            meta.addWidget(cached)
        meta.addStretch()
        meta.addWidget(label(listing_date(item.listed_on), 12, MUTED))
        self.toggle = button(
            "envelope" if item.is_read else "envelope-open",
            "",
            "标为未读" if item.is_read else "标为已读",
            lambda: panel.mark(item.notice_id, not item.is_read),
            color=MUTED,
            size=16,
        )
        self.toggle.setFixedSize(26, 25)
        meta.addWidget(self.toggle)
        column.addLayout(meta)
        line = QHBoxLayout()
        line.setSpacing(7)
        if not item.is_read:
            dot = glyph("circle-fill", ACCENT, 9)
            line.addWidget(dot, 0, Qt.AlignmentFlag.AlignTop)
            dot.setContentsMargins(0, 5, 0, 0)
            dot.setFixedHeight(18)
        title = label(item.title, 15, MUTED if item.is_read else INK, bold=not item.is_read)
        title.setWordWrap(True)
        title.setMinimumWidth(0)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        line.addWidget(title, 1)
        column.addLayout(line)
        if reason := panel.matches.get(item.notice_id):
            why = label("", 12, ACCENT)
            why.setText(
                why.fontMetrics().elidedText(f"匹配{reason}", Qt.TextElideMode.ElideRight, 268)
            )
            column.addWidget(why)
        extra = "  ·  ".join(filter(None, (item.event_time, item.location)))
        if extra:
            info = QHBoxLayout()
            info.addWidget(glyph("calendar-blank" if item.event_time else "map-pin", MUTED, 15))
            detail = label("", 12, MUTED)
            detail.setText(detail.fontMetrics().elidedText(extra, Qt.TextElideMode.ElideRight, 258))
            detail.setToolTip(tip_text(extra))
            info.addWidget(detail, 1)
            column.addLayout(info)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def sizeHint(self):
        return QSize(250, self.heightForWidth(max(250, self.width())))

    def heightForWidth(self, width):
        return self.layout().totalHeightForWidth(width)


class NoticePanel(QFrame):
    alerts = Signal(int, bool)
    unread_changed = Signal(int)
    dismissed = Signal()
    stopped = Signal()
    account_requested = Signal()
    identity_changed = Signal()

    notice_event = Signal(object)

    @property
    def active(self):
        return self.inbox.active or self.stopping

    @property
    def busy(self):
        return self._busy or self._connecting

    def __init__(self, inbox: NoticeService):
        super().__init__()
        self.setObjectName("noticePanel")
        self.inbox = inbox
        self.notice_event.connect(self.on_notice_event, Qt.ConnectionType.QueuedConnection)
        self.inbox.listener = self.notice_event.emit
        self.background = False
        self.requested_item = None
        self._busy = False
        self._connecting = False
        self.stopping = False
        self._connected = False
        self._refresh_after = 0.0
        self.warning = ""
        self.matches = {}
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.scheduled_sync)
        try:
            self.prefs = self.inbox.options()
        except StorageError:
            self.prefs = InboxOptions()
        self.offset = 0
        self.current = None
        self.last_sync = (
            f"{self.prefs.last_sync:%m-%d %H:%M} 已同步" if self.prefs.last_sync else ""
        )
        layout = QVBoxLayout(self)
        layout.setContentsMargins(17, 15, 17, 12)
        layout.setSpacing(9)
        header = QHBoxLayout()
        header.addWidget(glyph("bell", ACCENT, 21))
        header.addWidget(label("公文通", 18, INK, bold=True))
        header.addWidget(chip("深圳大学"))
        header.addStretch()
        self.account_btn = button(
            "user-circle", "", "校园账号", self.account_requested.emit, color=MUTED, size=18
        )
        header.addWidget(self.account_btn)
        self.options = button("sliders-horizontal", "", "同步选项", self.menu, color=MUTED, size=17)
        header.addWidget(self.options)
        self.close_button = button("x", "", "收起公文通", self.dismissed, color=MUTED, size=17)
        header.addWidget(self.close_button)
        layout.addLayout(header)
        self.message = label("", 13, ACCENT)
        self.message.setWordWrap(True)
        self.message.hide()
        layout.addWidget(self.message)
        self.views = QStackedWidget()
        self.views.addWidget(self.list_view())
        self.views.addWidget(self.detail_view())
        layout.addWidget(self.views, 1)
        self.debounce = QTimer(self, singleShot=True, interval=160)
        self.debounce.timeout.connect(self.reset_page)
        self.search.textChanged.connect(lambda: self.debounce.start())
        self.update_schedule()

    def list_view(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        top = QHBoxLayout()
        self.summary = label("本地收件箱", 13, MUTED)
        top.addWidget(self.summary, 1)
        self.sync_btn = button(
            "arrows-clockwise",
            "立即同步",
            "增量同步六个栏目",
            self.sync,
            role="subtle",
            color=ACCENT,
            size=16,
        )
        top.addWidget(self.sync_btn)
        layout.addLayout(top)
        self.search = LineEdit()
        self.search.setObjectName("noticeSearch")
        self.search.setPlaceholderText("搜索标题、时间或地点")
        self.search.setAccessibleName("搜索本地公文")
        self.search.addAction(icon("magnifying-glass"), LineEdit.ActionPosition.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        layout.addWidget(self.search)
        segment = QFrame(objectName="noticeTabs")
        tabs = QHBoxLayout(segment)
        tabs.setContentsMargins(4, 4, 4, 4)
        tabs.setSpacing(3)
        self.tabs = QButtonGroup(self)
        for index, title in enumerate(("全部公文", "未读", "已缓存", "为我推荐")):
            tab = QPushButton(title)
            tab.setCursor(Qt.CursorShape.PointingHandCursor)
            tab.setObjectName("noticeTab")
            tab.setCheckable(True)
            self.tabs.addButton(tab, index)
            tab.setChecked(index == 0)
            tabs.addWidget(tab, 1)
        self.tabs.idClicked.connect(self.reset_page)
        layout.addWidget(segment)
        filters = QHBoxLayout()
        self.category = QComboBox()
        self.category.setObjectName("noticeFilter")
        self.category.setAccessibleName("选择公文栏目")
        self.category.addItem("全部栏目", None)
        for name in CATEGORIES:
            self.category.addItem(name, name)
        self.category.currentIndexChanged.connect(self.reset_page)
        filters.addWidget(self.category)
        self.tally = label("", 12, MUTED)
        filters.addWidget(self.tally)
        filters.addStretch()
        self.mark_all = button(
            "checks",
            "全部已读",
            "将筛选结果全部标为已读",
            self.mark_matching,
            role="subtle",
            color=ACCENT,
            size=15,
        )
        filters.addWidget(self.mark_all)
        layout.addLayout(filters)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        self.blank = QWidget()
        empty = QVBoxLayout(self.blank)
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setSpacing(12)
        center = Qt.AlignmentFlag.AlignHCenter
        art = glyph("tray", ACCENT, 43)
        art.setFixedSize(80, 80)
        art.setAlignment(Qt.AlignmentFlag.AlignCenter)
        art.setObjectName("emptyMark")
        empty.addWidget(art, 0, center)
        self.blank_title = label("", 17, INK, bold=True)
        empty.addWidget(self.blank_title, 0, center)
        self.blank_help = label("", 13, MUTED)
        self.blank_help.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.blank_help.setWordWrap(True)
        empty.addWidget(self.blank_help)
        empty.addSpacing(3)
        self.login = button(
            "sign-in",
            "登录并同步",
            "在应用内登录并后台同步",
            self.sync,
            role="primary",
            color="white",
            size=16,
        )
        empty.addWidget(self.login, 0, center)
        layout.addWidget(self.blank, 1)
        layout.addWidget(QFrame(objectName="line"))
        footer = QHBoxLayout()
        self.settings_btn = button(
            "bell",
            "同步与提醒",
            "定时同步与消息提醒",
            self.settings,
            role="subtle",
            color=ACCENT,
            size=15,
        )
        footer.addWidget(self.settings_btn)
        footer.addStretch()
        self.prev = button(
            "caret-left", "", "上一页", lambda: self.move_page(-1), color=MUTED, size=16
        )
        self.next = button(
            "caret-right", "", "下一页", lambda: self.move_page(1), color=MUTED, size=16
        )
        self.page_number = label("", 12, MUTED)
        for widget in (self.prev, self.page_number, self.next):
            footer.addWidget(widget)
        layout.addLayout(footer)
        return page

    def detail_view(self):
        page = QWidget()
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        nav = QHBoxLayout()
        self.back = button(
            "caret-left",
            "返回列表",
            "返回公文列表",
            self.return_to_list,
            role="subtle",
            color=ACCENT,
            size=16,
        )
        nav.addWidget(self.back)
        nav.addStretch()
        self.toggle = button(
            "envelope",
            "标为未读",
            "切换阅读状态",
            self.toggle_current,
            role="subtle",
            color=ACCENT,
            size=16,
        )
        nav.addWidget(self.toggle)
        layout.addLayout(nav)
        layout.addWidget(QFrame(objectName="line"))
        self.article = TextBrowser()
        self.article.setOpenLinks(False)
        self.article.setOpenExternalLinks(False)
        self.article.setAccessibleName("公文正文")
        layout.addWidget(self.article, 1)
        layout.addWidget(QFrame(objectName="line"))
        footer = QHBoxLayout()
        footer.addWidget(
            button(
                "arrow-square-out",
                "查看原文",
                "用系统浏览器访问学校原文，可能需要重新登录",
                self.original,
                role="subtle",
                color=ACCENT,
                size=16,
            )
        )
        footer.addStretch()
        footer.addWidget(
            button(
                "arrows-clockwise",
                "刷新正文",
                "从公文通重新获取正文",
                self.refresh_detail,
                role="subtle",
                color=ACCENT,
                size=16,
            )
        )
        layout.addLayout(footer)
        return page

    def filters(self):
        return {
            "category": self.category.currentData(),
            "unread_only": self.tabs.checkedId() == 1,
            "cached_only": self.tabs.checkedId() == 2,
            "search": self.search.text(),
            "notice_ids": tuple(self.matches) if self.tabs.checkedId() == 3 else None,
        }

    def reset_page(self):
        self.offset = 0
        self.reload()

    def move_page(self, direction):
        self.offset = max(self.offset + direction * PAGE_SIZE, 0)
        self.reload()

    def notify(self, message="", *, error=False):
        tint(self.message, DANGER if error else ACCENT)
        self.message.setText(message)
        self.message.setVisible(bool(message))

    def reload(self, *, keep_position=False):
        self.debounce.stop()
        try:
            filters = self.filters()
            page = self.inbox.page(
                recommended=self.tabs.checkedId() == 3,
                offset=self.offset,
                limit=PAGE_SIZE,
                **filters,
            )
            self.matches, self.offset = page.matches, page.offset
            total, unread, items, empty = page.total, page.unread, page.items, page.empty
            self.unread_changed.emit(page.all_unread)
        except StorageError:
            self.notify("暂时无法读取本地收件箱，请稍后重试。", error=True)
            return
        self.update_login()
        self.sync_btn.setVisible(not empty)
        self.mark_all.setEnabled(unread > 0)
        self.tally.setText(f"{unread} 条未读")
        self.scroll.setVisible(bool(items))
        self.blank.setVisible(not items)
        self.login.setVisible(empty)
        if empty:
            self.blank_title.setText("同步深大公文通")
            self.blank_help.setText("在后台同步六个栏目的通知。")
        elif not items and self.tabs.checkedId() == 3:
            self.blank_title.setText(
                "暂无匹配的推荐" if self.prefs.personalized else "个性化推荐已关闭"
            )
            self.blank_help.setText(
                "试试其他筛选条件，或在「个人记忆 → 关于我」添加全局兴趣和目标。"
                if self.prefs.personalized
                else "可以在下方「同步与提醒」开启。"
            )
        elif not items:
            self.blank_title.setText(
                "没有匹配的公文"
                if filters["search"]
                else "没有未读公文"
                if filters["unread_only"]
                else "暂无缓存正文"
                if filters["cached_only"]
                else "该栏目暂无公文"
            )
            self.blank_help.setText(
                "换个关键词或栏目试试。"
                if filters["search"]
                else "打开公文后，可在这里离线重读。"
                if filters["cached_only"]
                else "可以切换栏目或同步最新公文。"
            )
        self.prev.setEnabled(self.offset > 0)
        self.next.setEnabled(self.offset + PAGE_SIZE < total)
        self.page_number.setText(
            f"{self.offset // PAGE_SIZE + 1} / {(total + PAGE_SIZE - 1) // PAGE_SIZE} 页"
            if total
            else "0 条"
        )
        old_scroll = self.scroll.verticalScrollBar().value() if keep_position else 0
        content = QWidget()
        rows = QVBoxLayout(content)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(1)
        for item in items:
            rows.addWidget(NoticeRow(item, self))
            rows.addWidget(QFrame(objectName="line"))
        rows.addStretch()
        old = self.scroll.takeWidget()
        if old:
            old.deleteLater()
        self.scroll.setWidget(content)
        self.scroll.verticalScrollBar().setValue(old_scroll)

    def return_to_list(self):
        self.views.setCurrentIndex(0)
        self.current = None
        self.article.clear()
        self.notify()
        self.reload(keep_position=True)

    def show_recommended(self):
        self.search.clear()
        self.category.setCurrentIndex(0)
        self.tabs.button(3).setChecked(True)
        self.offset = 0
        self.return_to_list()

    def mark_matching(self):
        filters = self.filters()
        filters.pop("unread_only")
        try:
            count = self.inbox.count(unread_only=True, **filters)
            if not count:
                return
            answer = QMessageBox.question(
                self,
                "全部标为已读",
                f"将当前筛选结果中全部 {count} 条未读公文标为已读？包含其他页。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if answer == QMessageBox.StandardButton.Yes:
                self.inbox.mark_all_read(**filters)
                self.reload(keep_position=True)
        except StorageError:
            self.notify("批量标记失败，请稍后重试。", error=True)

    def mark(self, key, read):
        try:
            self.inbox.mark_read(key, read=read)
            if self.current:
                self.set_read(read)
                self.unread_changed.emit(self.inbox.unread_count())
            else:
                self.reload(keep_position=True)
        except (BoardError, StorageError):
            self.notify("无法更改阅读状态，请重新打开收件箱。", error=True)

    def set_read(self, read):
        self.is_read = read
        text = "标为未读" if read else "标为已读"
        self.toggle.setText("  " + text)
        self.toggle.setAccessibleName(text)
        self.toggle.setIcon(icon("envelope" if read else "envelope-open", ACCENT))

    def toggle_current(self):
        self.mark(self.current.notice_id, not self.is_read)

    def original(self):
        if not QDesktopServices.openUrl(QUrl(self.current.url)):
            self.notify("无法打开系统浏览器。", error=True)

    def open_item(self, item):
        self.notify()
        if not item.cached:
            self.request(item)
            return
        try:
            self.show_detail(item, self.inbox.read_notice(item.notice_id))
        except (BoardError, StorageError, ValueError):
            self.notify("无法读取缓存，请重新同步或联网刷新正文。", error=True)

    def show_detail(self, item: InboxItem, detail: NoticeDetail):
        self.current = item
        self.set_read(True)
        self.views.setCurrentIndex(1)
        # 仅把经过转义的文本交给 Qt，不渲染来自公文的 HTML、外链或远程图片。
        meta = [item.category]
        if detail.publisher:
            meta.append(detail.publisher)
        if detail.published_at:
            meta.append(detail.published_at.strftime("%Y-%m-%d %H:%M"))
        elif item.listed_on:
            meta.append(str(item.listed_on))
        if detail.updated_at:
            meta.append(detail.updated_at.strftime("%Y-%m-%d %H:%M 更新"))
        body = escape(detail.body).replace("\n", "<br>")
        if detail.has_media_or_links:
            body += f"<p style='color:{MUTED}'>图片、附件或链接请在学校原文中查看。</p>"
        self.article.setHtml(
            f"<div style='font-size:15px;color:{INK}'>"
            f"<p style='font-size:19px;font-weight:600;line-height:135%'>{escape(item.title)}</p>"
            f"<p style='color:{MUTED};font-size:13px'>{escape('  ·  '.join(meta))}</p>"
            f"<p style='line-height:145%'>{body}</p></div>"
        )
        self.article.verticalScrollBar().setValue(0)
        try:
            self.unread_changed.emit(self.inbox.unread_count())
        except StorageError:
            self.notify("未读数暂时无法更新。", error=True)

    def sync(self):
        self.request()

    @property
    def _ready(self):
        return (
            not self._connecting
            and self.inbox.ready
            and not self.inbox.paused
            and not self.inbox.connecting
        )

    def open_inbox(self):
        """先展示本地结果。翻页、搜索等仅调用 reload，不触发联网。"""
        self.reload(keep_position=True)
        if self._ready:
            self._connected = True
            self._refresh_on_open()
        else:
            self.update_schedule()

    def connection_changed(self):
        """账号中心负责连接，面板仅在本次连接刚就绪时决定是否更新列表。"""
        # 等待 Qt 收到恢复完成事件后再开放手动刷新，避免与首次同步争用。
        self._connecting = self.inbox.connecting
        self.update_login()
        ready = self._ready
        if ready == self._connected:
            return
        self._connected = ready
        self.update_schedule()
        if ready and (self.prefs.interval or not self.isHidden()):
            self._refresh_on_open()

    def _refresh_on_open(self):
        if monotonic() < self._refresh_after or self.busy or self.inbox.busy or self.stopping:
            return
        self.request(reuse_only=True)

    def update_login(self):
        connecting = self._connecting or self.inbox.connecting
        self.login.setDisabled(self.busy or connecting)
        self.sync_btn.setDisabled(self.busy or connecting)
        summary = self.last_sync or "本地收件箱"
        if connecting:
            action = "正在连接…"
            summary = "正在连接公文通…"
        elif self._ready:
            action = "立即同步"
        elif self.inbox.needs_login(self.prefs):
            action = "登录并同步"
        else:
            action = "连接并同步"
        if not connecting and self.inbox.paused:
            summary = "连接已暂停 · 仅显示缓存"
        self.summary.setText(summary)
        self.login.setText("  " + action)
        self.login.setToolTip(action)

    def connecting(self, job, error=""):
        self.set_busy(job is not None)
        self.notify(error, error=bool(error))

    def account_changed(self, warning):
        self.warning = warning
        try:
            self.prefs = self.inbox.options()
        except StorageError:
            self.warning = "暂时无法读取登录设置，请重新打开收件箱。"

    def signed_out(self):
        self._connecting = False
        self._connected = False
        self._refresh_after = 0.0
        self.account_changed("")
        self.update_schedule()
        self.set_busy(False)
        self.notify("已退出校园账号。")

    def settings(self):
        panel = Panel(self, "同步与提醒", "bell")
        panel.setMinimumWidth(468)
        period = QComboBox()
        period.setAccessibleName("定时同步")
        for minutes in INTERVALS:
            period.addItem(f"每 {minutes} 分钟" if minutes else "关闭定时同步", minutes)
        period.setCurrentIndex(INTERVALS.index(self.prefs.interval))
        row = QHBoxLayout()
        row.addWidget(label("定时同步", 14, bold=True))
        row.addStretch()
        row.addWidget(period)
        panel.body.addLayout(row)
        panel.info("连接后，打开收件箱会自动更新。开启定时同步后，收起面板也会按所选间隔更新。")
        personal = panel.setting(
            "为我推荐",
            "在本机根据全局兴趣、目标、研究方向、专业和学院匹配公文。排除仅本机查看和已停用的条目。首次导入不提醒。",
            self.prefs.personalized,
        )
        alerts = panel.setting(
            "系统通知",
            "新推荐会在应用内提示。开启后也尝试发送系统通知，仅显示条数。",
            self.prefs.desktop_alerts,
        )
        alerts.setEnabled(personal.isChecked())
        personal.toggled.connect(alerts.setEnabled)
        panel.buttons("保存设置")
        if panel.exec() == QDialog.DialogCode.Accepted:
            try:
                self.inbox.configure(
                    interval=period.currentData(),
                    personalized=personal.isChecked(),
                    desktop_alerts=personal.isChecked() and alerts.isChecked(),
                )
                self.prefs = self.inbox.options()
                self.update_schedule()
                self.reload(keep_position=True)
                if self.prefs.interval and not self._ready:
                    self.notify("公文通连接后将自动开始定时同步。")
                else:
                    self.notify()
            except StorageError:
                self.notify("保存同步设置失败，请重试。", error=True)
        panel.deleteLater()

    def update_schedule(self):
        self.timer.stop()
        if not self._ready:
            self._connected = False
        interval = self.prefs.interval
        text = "同步与提醒"
        if interval:
            if self._ready and not self.stopping:
                self.timer.start(interval * 60_000)
                text = f"每 {interval} 分钟同步"
            else:
                text = "定时同步已暂停"
        self.settings_btn.setText("  " + text)
        hint = "收起公文通"
        if self._ready:
            hint += "，继续定时同步" if interval else "，保留本次登录供聊天使用"
        self.close_button.setToolTip(hint)

    def scheduled_sync(self):
        if not self.prefs.interval or not self._ready or self.stopping:
            return
        if self.busy or self.inbox.busy:
            self.timer.start(15_000)
            return
        self.request(reuse_only=True)

    def on_notice_event(self, event):
        if self.stopping and event.kind != NoticeKind.STOPPED:
            return
        match event.kind:
            case NoticeKind.START:
                self.background = event.background
                self.set_busy(True)
                if event.background:
                    self.requested_item = None
            case NoticeKind.PROGRESS if self.busy:
                self.notify(event.text)
            case NoticeKind.VERIFY:
                # 业务查询不弹认证框。验证码仅由账号中心的显式登录处理。
                self.inbox.respond(event.request_id, None)
            case NoticeKind.ACCOUNT:
                self.account_changed(event.text)
            case NoticeKind.COMPLETE:
                self.completed(event.data, peek=event.peek)
            case NoticeKind.FAILED:
                self.failed(event.text)
            case NoticeKind.RETRY:
                self.retry_later(event.text)
            case NoticeKind.SIGNED_OUT:
                self.signed_out()
            case NoticeKind.STOPPED:
                self.finished()
        if event.kind in (
            NoticeKind.COMPLETE,
            NoticeKind.FAILED,
            NoticeKind.STOPPED,
            NoticeKind.RETRY,
        ):
            self.update_login()
            self.identity_changed.emit()

    def refresh_detail(self):
        self.request(self.current, refresh=True)

    def menu(self):
        menu = Menu(self)
        menu.item("同步与提醒…", "sliders-horizontal", self.settings)
        if not self.current:
            menu.item(
                "重新检查首页和所有栏目", "arrows-clockwise", lambda: self.request(refresh=True)
            )
        else:
            menu.item("刷新正文", "arrow-clockwise", self.refresh_detail)
        menu.exec(self.options.mapToGlobal(self.options.rect().bottomRight()))
        menu.deleteLater()

    def request(self, item=None, *, refresh=False, reuse_only=False, peek=False):
        if self.stopping:
            return
        if self.busy or self.inbox.connecting:
            if item is not None:
                self.notify("公文通正在更新，请稍后再读取正文。")
            return
        self.warning = ""
        if not (reuse_only or self._ready):

            def resume(window):
                target = window.notices
                if target is not self:
                    # 手动请求正在续接，切换工作区时仅展示新账号的缓存。
                    target._refresh_after = monotonic() + OPEN_REFRESH_SECONDS
                    window.open_inbox()
                    if item is not None:
                        target.notify("已切换账号，请在当前收件箱重新选择公文。")
                        return
                target._fetch(item, refresh, False, peek)

            self.window().campus_account.connect_service(CampusSystem.NOTICES, resume, owner=self)
            return
        self._fetch(item, refresh, reuse_only, peek)

    def _fetch(self, item, refresh, reuse_only, peek):
        self.background = reuse_only
        if not item:
            self.timer.stop()
        job = self.inbox.submit(
            NoticeRequest(item.notice_id if item else None, refresh, reuse_only, peek=peek)
        )
        if job is None:
            self.notify("公文通正在处理其他请求。")
            self.update_schedule()
            return
        if not item:
            self._refresh_after = monotonic() + OPEN_REFRESH_SECONDS
        self.requested_item = item
        self.set_busy(True)
        self.notify("正在连接深大公文通…")

    def set_busy(self, busy):
        self._busy = busy
        if not busy and not self.inbox.connecting:
            # 聊天发起的读取可能在打开收件箱时恢复会话，由该读取的完成事件收尾。
            self._connecting = False
        self.options.setDisabled(busy)
        self.account_btn.setDisabled(busy)
        # 同步期间仍允许筛选、翻页、查看已缓存正文。
        self.update_login()

    def retry_later(self, message):
        if self.stopping:
            return
        self.set_busy(False)
        self.update_schedule()
        if self.timer.isActive() and not self.requested_item:
            message += "将在下个同步周期重试。"
        self.notify(message, error=True)

    def failed(self, message):
        self.update_schedule()
        if not self.stopping:
            self.set_busy(False)
            self.notify(message, error=True)

    def completed(self, result, *, peek=False):
        if self.stopping:
            return
        if isinstance(result, SyncResult) or not self.timer.isActive():
            self.update_schedule()
        self.set_busy(False)
        self.notify()
        if isinstance(result, SyncResult):
            self._refresh_after = monotonic() + OPEN_REFRESH_SECONDS
            self.last_sync = f"{datetime.now():%H:%M} 同步 · 新增 {result.added} 条"
            if result.failures:
                self.notify("、".join(result.failures) + "同步不完整，下次将重试。", error=True)
            if self.background:
                self.reload(keep_position=True)
            else:
                self.reset_page()
            try:
                hits = self.inbox.alert_count(result)
                if hits:
                    self.alerts.emit(hits, self.prefs.desktop_alerts)
            except StorageError:
                self.notify("公文已同步，暂时无法筛选推荐。", error=True)
        elif not peek and self.requested_item is not None:
            self.show_detail(self.requested_item, result)
        if self.warning:
            self.notify(self.warning, error=True)

    def stop(self, *, clear_session=True):
        if self.busy:
            self.window().campus_account.dismiss(self)
        self.timer.stop()
        if self.inbox.active and not self.stopping:
            self.stopping = True
            self.set_busy(True)
            self.notify("正在结束后台会话…")
            self.inbox.stop(clear_session=clear_session)

    def finished(self):
        self.stopping = False
        self._connecting = False
        self._connected = False
        self._refresh_after = 0.0
        self.account_changed("")
        self.update_schedule()
        self.set_busy(False)
        self.notify()
        self.reload(keep_position=True)
        self.stopped.emit()
