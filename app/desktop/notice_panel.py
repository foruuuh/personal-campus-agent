"""公文通侧栏。界面只读本地列表，认证、联网和系统凭据存储操作在后台串行执行。"""

from datetime import date, datetime
from html import escape
from time import monotonic, time

from PySide6.QtCore import QEvent, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QApplication,
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QGridLayout,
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
from app.desktop.theme import ACCENT, DANGER, INK, MUTED, glyph, icon, label, tint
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


def listing_date(day):
    if day is None:
        return "日期未标明"
    today = date.today()
    if day == today:
        return "今天"
    if (today - day).days == 1:
        return "昨天"
    return f"{day.month}月{day.day}日" if day.year == today.year else day.isoformat()


class NoticeRow(QPushButton):
    """整行打开正文，行内操作只修改已读状态。"""

    def __init__(self, item: InboxItem, panel):
        super().__init__()
        self.notice_id = item.notice_id
        self.scroll = panel.scroll
        self.setObjectName("noticeRow")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAccessibleName(("已读 " if item.is_read else "未读 ") + item.title)
        self.clicked.connect(lambda: panel.open_item(item))
        # 元数据和标题使用同一条左边线，已读后保留圆点的位置。
        grid = QGridLayout(self)
        grid.setContentsMargins(6, 8, 8, 11)
        grid.setHorizontalSpacing(0)
        grid.setVerticalSpacing(4)
        grid.setColumnMinimumWidth(0, 15)
        grid.setColumnStretch(1, 1)
        meta = QHBoxLayout()
        meta.setSpacing(4)
        if not item.is_read:
            grid.addWidget(glyph("circle-fill", ACCENT, 8), 0, 0, Qt.AlignmentFlag.AlignLeft)
        source = [item.category, listing_date(item.listed_on)]
        if item.cached:
            source.append("离线可读")
        summary = "  ·  ".join(source)
        self.setAccessibleDescription(summary)
        meta.addWidget(label(summary, 12, MUTED), 1)
        action = "标为未读" if item.is_read else "标为已读"
        self.toggle = QPushButton(action, objectName="noticeMark")
        self.toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.toggle.setToolTip(action)
        self.toggle.setAccessibleName(f"{action} {item.title}")
        self.toggle.clicked.connect(lambda: panel.mark(item.notice_id, not item.is_read))
        self.toggle.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        policy = self.toggle.sizePolicy()
        policy.setRetainSizeWhenHidden(True)
        self.toggle.setSizePolicy(policy)
        self.toggle.hide()
        self.installEventFilter(self)
        self.toggle.installEventFilter(self)
        meta.addWidget(self.toggle)
        grid.addLayout(meta, 0, 1)
        title = label(item.title, 14, MUTED) if item.is_read else label(item.title, role="itemTitle")
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        grid.addWidget(title, 1, 1)
        extra = "  ·  ".join(filter(None, (item.event_time, item.location)))
        if extra:
            self._detail("calendar-blank" if item.event_time else "map-pin", extra, MUTED)
        if reason := panel.matches.get(item.notice_id):
            self._detail("sparkle", reason, ACCENT)
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)

    def eventFilter(self, obj, event):
        kind = event.type()
        if kind == QEvent.Type.FocusIn or (obj is self and kind == QEvent.Type.Enter):
            self.toggle.show()
            if kind == QEvent.Type.FocusIn and event.reason() in (
                Qt.FocusReason.TabFocusReason, Qt.FocusReason.BacktabFocusReason
            ):
                self.scroll.ensureWidgetVisible(self, 0, 0)
        elif kind == QEvent.Type.FocusOut or (obj is self and kind == QEvent.Type.Leave):
            # Tab 从一行移到其标记按钮时，等待新的焦点就位再收起操作。
            QTimer.singleShot(0, self, self._update_toggle)
        elif kind == QEvent.Type.KeyPress and not event.modifiers():
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                obj.click()
                return True
            if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down):
                # 方向键逐条浏览，Tab 进入当前条目的已读操作。
                rows = self.parentWidget().findChildren(NoticeRow)
                step = 1 if event.key() == Qt.Key.Key_Down else -1
                target = rows.index(self) + step
                if 0 <= target < len(rows):
                    rows[target].setFocus(Qt.FocusReason.TabFocusReason)
                return True
        return super().eventFilter(obj, event)

    def _update_toggle(self):
        self.toggle.setVisible(self.underMouse() or self.hasFocus() or self.toggle.hasFocus())

    def _detail(self, symbol, text, color):
        row = QHBoxLayout()
        row.setSpacing(6)
        row.addWidget(glyph(symbol, color, 14), 0, Qt.AlignmentFlag.AlignTop)
        detail = label(text, 12, color)
        detail.setWordWrap(True)
        detail.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(detail, 1)
        grid = self.layout()
        grid.addLayout(row, grid.rowCount(), 1)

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
        self._due_at = None
        # 系统休眠时有的平台会暂停 Qt 的倒计时。只在同步开启时检查本机时钟。
        self._wake_check = QTimer(self, interval=60_000)
        self._wake_check.timeout.connect(self.catch_up)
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
        layout.setContentsMargins(15, 12, 15, 10)
        layout.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(5)
        header.addWidget(glyph("bell", ACCENT, 21))
        header.addWidget(label("公文通", role="pageTitle"))
        header.addStretch()
        self.account_btn = button(
            "user-circle",
            "账号",
            "校园账号",
            self.account_requested.emit,
            role="noticeOption",
            color=MUTED,
            size=17,
        )
        header.addWidget(self.account_btn)
        self.options = button(
            "sliders-horizontal",
            "选项",
            "同步选项",
            self.menu,
            role="noticeOption",
            color=MUTED,
            size=16,
        )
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
        self.summary = label("本地收件箱", 12, MUTED)
        self.summary.setWordWrap(True)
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
        self.filter_bar = QWidget()
        controls = QVBoxLayout(self.filter_bar)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        layout.addWidget(self.filter_bar)
        self.search = LineEdit()
        self.search.setObjectName("noticeSearch")
        self.search.setPlaceholderText("搜索标题、时间或地点")
        self.search.setAccessibleName("搜索本地公文")
        self.search.addAction(icon("magnifying-glass"), LineEdit.ActionPosition.LeadingPosition)
        self.search.setClearButtonEnabled(True)
        controls.addWidget(self.search)
        segment = QFrame(objectName="noticeTabs")
        tabs = QHBoxLayout(segment)
        tabs.setContentsMargins(3, 3, 3, 3)
        tabs.setSpacing(2)
        self.tabs = QButtonGroup(self)
        for index, title in enumerate(("全部公文", "未读", "离线可读", "为我推荐")):
            tab = QPushButton(title)
            tab.setCursor(Qt.CursorShape.PointingHandCursor)
            tab.setObjectName("noticeTab")
            tab.setCheckable(True)
            self.tabs.addButton(tab, index)
            tab.setChecked(index == 0)
            tabs.addWidget(tab, 1)
        self.tabs.idClicked.connect(self.reset_page)
        controls.addWidget(segment)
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
        filters.addWidget(self.tally, 1)
        self.mark_all = QPushButton("全部标为已读", objectName="subtle")
        self.mark_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.mark_all.setToolTip("将当前筛选结果中的所有公文标为已读")
        self.mark_all.clicked.connect(self.mark_matching)
        filters.addWidget(self.mark_all)
        controls.addLayout(filters)
        self.scroll = QScrollArea()
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        self.blank = QWidget()
        empty = QVBoxLayout(self.blank)
        empty.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        empty.setSpacing(10)
        center = Qt.AlignmentFlag.AlignHCenter
        self.blank_icon = glyph("tray", ACCENT, 30)
        self.blank_icon.setFixedSize(54, 54)
        self.blank_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.blank_icon.setObjectName("serviceMark")
        empty.addWidget(self.blank_icon, 0, center)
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
        self.show_all = QPushButton("查看全部公文", objectName="subtle")
        self.show_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.show_all.clicked.connect(self.clear_filters)
        empty.addWidget(self.show_all, 0, center)
        self.recommend_settings = QPushButton("设置推荐", objectName="subtle")
        self.recommend_settings.setCursor(Qt.CursorShape.PointingHandCursor)
        self.recommend_settings.clicked.connect(self.settings)
        empty.addWidget(self.recommend_settings, 0, center)
        layout.addWidget(self.blank, 1)
        layout.addWidget(QFrame(objectName="line"))
        footer = QHBoxLayout()
        self.settings_btn = button(
            "gear",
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
        self.article.setObjectName("noticeArticle")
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

    def clear_filters(self):
        # 一次重置搜索、栏目和分组。仅刷新本机列表。
        self.search.clear()
        with QSignalBlocker(self.category):
            self.category.setCurrentIndex(0)
        self.tabs.button(0).setChecked(True)
        self.reset_page()

    def move_page(self, direction):
        self.offset = max(self.offset + direction * PAGE_SIZE, 0)
        self.reload()

    def notify(self, message="", *, error=False):
        tint(
            self.message,
            DANGER if error else ACCENT,
            "danger_surface" if error else "soft",
            "border-radius:8px; padding:6px 9px;",
        )
        self.message.setText(message)
        self.message.setVisible(bool(message))

    def reload(self, *, keep_position=False, focus_id=None):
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
        self.summary.setVisible(not empty)
        self.filter_bar.setVisible(not empty)
        for control in (self.prev, self.next):
            control.setVisible(total > PAGE_SIZE)
        self.page_number.setVisible(bool(total))
        self.tally.setVisible(bool(items))
        self.mark_all.setVisible(bool(items))
        self.mark_all.setEnabled(unread > 0)
        self.tally.setText(f"{unread} 条未读")
        self.scroll.setVisible(bool(items))
        self.blank.setVisible(not items)
        self.login.setVisible(empty)
        self.blank_icon.setVisible(empty)
        filtered = bool(filters["search"].strip() or filters["category"])
        disabled = self.tabs.checkedId() == 3 and not self.prefs.personalized and not filtered
        self.recommend_settings.setVisible(not empty and not items and disabled)
        self.show_all.setVisible(not empty and not items and not disabled)
        if empty:
            self.blank_title.setText("收件箱暂无公文")
            self.blank_help.setText("同步后可查看学校通知和讲座")
        elif not items:
            self.show_all.setText("清除筛选" if filtered else "查看全部公文")
            if filtered:
                title, help_text = "没有匹配的公文", "换个关键词或栏目试试"
            elif filters["unread_only"]:
                title, help_text = "没有未读公文", ""
            elif filters["cached_only"]:
                title, help_text = "暂无离线公文", "打开过的正文可以离线重读"
            elif disabled:
                title, help_text = "推荐已关闭", ""
            else:
                title, help_text = "暂无推荐", "在「个人记忆」中添加兴趣和目标"
            self.blank_title.setText(title)
            self.blank_help.setText(help_text)
        self.blank_help.setVisible(bool(self.blank_help.text()))
        self.prev.setEnabled(self.offset > 0)
        self.next.setEnabled(self.offset + PAGE_SIZE < total)
        self.page_number.setText(
            f"{self.offset // PAGE_SIZE + 1} / {(total + PAGE_SIZE - 1) // PAGE_SIZE} 页"
            if total > PAGE_SIZE
            else f"共 {total} 条"
        )
        old_scroll = self.scroll.verticalScrollBar().value() if keep_position else 0
        old = self.scroll.widget()
        restore_index = None
        if keep_position and old:
            for i, row in enumerate(old.findChildren(NoticeRow)):
                if row.notice_id == focus_id or row.hasFocus() or row.toggle.hasFocus():
                    focus_id = row.notice_id
                    restore_index = i
                    break
        content = QWidget()
        rows = QVBoxLayout(content)
        rows.setContentsMargins(0, 0, 0, 0)
        rows.setSpacing(2)
        for i, item in enumerate(items):
            row = NoticeRow(item, self)
            if row.notice_id == focus_id:
                restore_index = i
            rows.addWidget(row)
        rows.addStretch()
        old = self.scroll.takeWidget()
        if old:
            old.deleteLater()
        self.scroll.setWidget(content)
        self.scroll.verticalScrollBar().setValue(old_scroll)
        if restore_index is not None and self.scroll.isVisible():
            # 「未读」筛选中读完一条会从列表移除，焦点留在下一条。
            rows.itemAt(min(restore_index, len(items) - 1)).widget().setFocus()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.current:
            self.return_to_list()
            return
        super().keyPressEvent(event)

    def return_to_list(self):
        focus_id = self.current.notice_id if self.current and self.isVisible() else None
        self.views.setCurrentIndex(0)
        self.current = None
        self.article.clear()
        self.notify()
        self.reload(keep_position=True, focus_id=focus_id)

    def show_brief_item(self, key):
        """简报引用只复用现有连接。离线时先定位列表项，用户可自行选择是否联网。"""
        self.category.setCurrentIndex(0)
        self.tabs.button(0).setChecked(True)
        self.offset = 0
        item = self.inbox.preview(key)
        self.search.setText(item.title if item else "")
        self.return_to_list()
        if item is None:
            self.notify("这条公文已不在当前收件箱。")
        elif item.cached:
            self.open_item(item)
        elif self._ready and not self.busy:
            self.request(item, reuse_only=True)

    def show_recommended(self):
        self._show_group(3)

    def show_unread(self):
        self._show_group(1)

    def _show_group(self, index):
        with QSignalBlocker(self.search), QSignalBlocker(self.category):
            self.search.clear()
            self.category.setCurrentIndex(0)
        self.tabs.button(index).setChecked(True)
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
                f"将筛选出的 {count} 条公文标为已读？包含其他页。",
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
        reading = self.isAncestorOf(QApplication.focusWidget())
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
        # 让正文继承当前调色板，在阅读中切换主题时也无需重新加载或重置滚动位置。
        when = getattr(detail, "event_time", None) or item.event_time
        where = getattr(detail, "location", None) or item.location
        event = "  ·  ".join(filter(None, (when, where)))
        schedule = (
            f"<p style='font-size:13px;margin:0 0 14px;line-height:145%'>{escape(event)}</p>"
            if event else ""
        )
        paragraphs = escape(detail.body).replace("\r\n", "\n").split("\n\n")
        body = "".join(
            "<p style='margin:0 0 10px;line-height:155%'>" + part.replace("\n", "<br>") + "</p>"
            for part in paragraphs if part.strip()
        )
        note = (
            "<p style='font-size:13px'>图片、附件和链接请查看原文。</p>"
            if detail.has_media_or_links
            else ""
        )
        self.article.setHtml(
            f"<p style='font-size:12px;line-height:135%;margin:0 0 8px'>{escape('  ·  '.join(meta))}</p>"
            f"<p style='font-size:18px;font-weight:600;line-height:135%;margin:0 0 16px'>{escape(item.title)}</p>"
            f"{schedule}{body}{note}"
        )
        self.article.verticalScrollBar().setValue(0)
        if reading:
            self.article.setFocus()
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
        if ready and not self.busy:
            self.notify()
            if self.prefs.interval or not self.isHidden():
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
        symbol = "arrows-clockwise"
        if connecting:
            action, hint = "连接中…", "正在连接公文通"
        elif self._ready:
            action, hint = "立即同步", "增量同步六个栏目"
        elif self.inbox.needs_login(self.prefs):
            action, hint = "登录并同步", "登录校园账号并同步公文"
            symbol = "sign-in"
        else:
            action, hint = "连接并同步", "连接公文通并同步六个栏目"
        if not connecting and self.inbox.paused:
            summary = "连接已暂停 · 仅显示本地公文"
        self.summary.setText(summary)
        for control, color in ((self.login, "white"), (self.sync_btn, ACCENT)):
            if control.property("symbol") != symbol:
                control.setProperty("symbol", symbol)
                control.setIcon(icon(symbol, color))
            control.setText("  " + action)
            control.setAccessibleName(action)
            control.setToolTip(hint)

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
        row.addWidget(label("定时同步", role="itemTitle"))
        row.addStretch()
        row.addWidget(period)
        panel.body.addLayout(row)
        panel.info("已连接时，打开收件箱会自动刷新。首次同步不推送。")
        personal = panel.setting(
            "为我推荐",
            "根据可共享的兴趣、目标和学业信息匹配新公文。",
            self.prefs.personalized,
        )
        local = getattr(self.window(), "local", True)
        semantic = panel.setting(
            "模型精筛",
            "本地模式下已暂停。"
            if local
            else "将新增未读公文的标题、可共享的兴趣和研究方向发给模型，可能收费。",
            self.prefs.llm_filter,
        )
        semantic.setEnabled(personal.isChecked() and not local)
        personal.toggled.connect(lambda enabled: semantic.setEnabled(enabled and not local))
        alerts = panel.setting(
            "系统通知",
            "仅显示新推荐条数",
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
                    llm_filter=personal.isChecked() and semantic.isChecked(),
                )
                old_interval = self.prefs.interval
                self.prefs = self.inbox.options()
                self.update_schedule()
                self.reload(keep_position=True)
                if self.prefs.interval and not self._ready:
                    self.notify("公文通连接后将自动开始定时同步。")
                elif self.prefs.interval and not old_interval:
                    self._refresh_on_open()
                else:
                    self.notify()
            except StorageError:
                self.notify("保存同步设置失败，请重试。", error=True)
        panel.deleteLater()

    def stop_schedule(self):
        self.timer.stop()
        self._wake_check.stop()
        self._due_at = None

    def update_schedule(self, *, reset=False):
        if not self._ready:
            self._connected = False
        interval = self.prefs.interval
        if interval and self._ready and not self.stopping:
            period = interval * 60_000
            if reset or not self.timer.isActive() or self.timer.interval() != period:
                self._due_at = time() + interval * 60
                self.timer.start(period)
                self._wake_check.start()
            text = f"每 {interval} 分钟同步"
        else:
            self.stop_schedule()
            text = "定时同步 · 已暂停" if interval else "定时同步 · 已关闭"
        self.settings_btn.setText("  " + text)
        self.settings_btn.setAccessibleName(text + "，设置同步与提醒")
        self.settings_btn.setToolTip(text + " · 设置同步与提醒")
        hint = "收起公文通"
        if self._ready:
            hint += "，继续定时同步" if interval else "，保留本次登录供聊天使用"
        self.close_button.setToolTip(hint)

    def catch_up(self):
        if self.timer.isActive() and self._due_at is not None and time() >= self._due_at:
            self.scheduled_sync()

    def scheduled_sync(self):
        if not self.prefs.interval or not self._ready or self.stopping:
            self.stop_schedule()
            return
        if self.busy or self.inbox.busy:
            self._due_at = time() + 15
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
            case NoticeKind.FILTERED:
                # 精筛不占用连接，不干预后续请求或切换正在阅读的公文。
                if self.tabs.checkedId() == 3:
                    self.reload(keep_position=True)
                if event.text and not self.busy:
                    self.notify(event.text)
                self.deliver_updates(event.data)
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
            menu.item("刷新所有栏目", "arrows-clockwise", lambda: self.request(refresh=True))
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
            self.stop_schedule()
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
        self.update_schedule(reset=not self.requested_item)
        if self.timer.isActive() and not self.requested_item:
            message += "将在下个同步周期重试。"
        self.notify(message, error=True)

    def failed(self, message):
        if not self.stopping:
            self.set_busy(False)
            self.update_schedule()
            self.notify(message, error=True)

    def completed(self, result, *, peek=False):
        if self.stopping:
            return
        # 聊天发起的读取也可能在后台恢复了连接。先清除连接中状态，再启动计时。
        self.set_busy(False)
        self._connected = self._ready
        if isinstance(result, SyncResult) or not self.timer.isActive():
            self.update_schedule(reset=isinstance(result, SyncResult))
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
            if not (self.prefs.llm_filter and self.inbox.filter_updates(result)):
                self.deliver_updates(result)
        elif not peek and self.requested_item is not None:
            self.show_detail(self.requested_item, result)
        if self.warning:
            self.notify(self.warning, error=True)

    def deliver_updates(self, result):
        try:
            hits = self.inbox.alert_count(result)
            if hits:
                self.alerts.emit(hits, self.prefs.desktop_alerts)
        except StorageError:
            self.notify("公文已同步，暂时无法筛选推荐。", error=True)

    def stop(self, *, clear_session=True):
        if self.busy:
            self.window().campus_account.dismiss(self)
        self.stop_schedule()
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
