"""桌面聊天与历史记录。每个会话独立恢复短期上下文。"""

from pathlib import Path

from PySide6.QtCore import QEasingCurve, QVariantAnimation, QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QColor, QIcon, QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QHBoxLayout,
    QInputDialog,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import LineEdit, Menu, PlainEdit
from app.desktop import dialogs
from app.desktop.campus_account import CampusAccountController
from app.desktop.access_card import AccessCard
from app.desktop.long_term import Organizer
from app.desktop.memory_panel import MemoryPanel
from app.desktop.external_panel import ExternalShelf
from app.desktop.memory_shelf import MemoryShelf
from app.desktop.notice_panel import NoticePanel
from app.desktop.overview import Dashboard, Welcome
from app.desktop.runtime import TurnWorker
from app.desktop.shuttle_panel import ShuttlePanel
from app.desktop.sports_panel import SportsPanel
from app.desktop.task_card import TaskCard
from app.desktop.booking_card import BookingCard
from app.desktop.task_panel import TaskPanel
from app.desktop.task_alerts import TaskAlerts
from app.desktop.briefing import BriefingController
from app.desktop.theme import (
    ACCENT,
    COLORS,
    HEADER_HEIGHT,
    MUTED,
    appearance,
    apply_theme,
    preferences,
    school_badge,
    school_icon,
    shortcut,
    tip_text,
)
from app.desktop.widgets import (
    HERE,
    ChatPage,
    Editor,
    ReplyRow,
    Starters,
    avatar,
    button,
    glyph,
    icon,
    label,
)
from app.services import CampusService, CampusSystem, Event, Kind, StorageError
from app.services.contracts import INDEPENDENT, MAIN, ChatScope, PausedTasks, RunStatus
from app.services.auth import AuthState, CampusAuthError


def choose_legacy_workspace(auth, parent=None):
    if not auth.legacy_pending:
        return
    label = auth.account_status().label
    answer = QMessageBox.question(
        parent,
        "保留旧版资料",
        f"将旧版的聊天、记忆、待办、公文和预约记录归入 {label} 吗？\n"
        "选择「否」会将旧资料单独保留在本机，其他账号也无法查看。",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    try:
        auth.resolve_legacy(accept=answer == QMessageBox.StandardButton.Yes)
    except (ValueError, CampusAuthError, StorageError):
        QMessageBox.warning(parent, "旧资料已保留", "当前无法归入旧资料，未覆盖任何记录。")


def shadow(widget, radius, y, alpha):
    effect = QGraphicsDropShadowEffect(widget)
    effect.setBlurRadius(radius)
    effect.setOffset(0, y)
    color = QColor(COLORS["shadow"])
    color.setAlpha(alpha)
    effect.setColor(color)
    widget.setGraphicsEffect(effect)


class Window(QWidget):
    def __init__(self, service: CampusService, model=None, *, local=False):
        super().__init__()
        self.service = service
        choose_legacy_workspace(service.auth)
        self.history = service.history
        self.workspace = service.owner
        self._drafts = {}
        self.topics = {topic.id: topic.name for topic in self.history.topics()}
        self.model = model
        self.local = local or not model
        self.recall = self.extract = True
        self.worker = None
        self.closing = False
        self.organizer = Organizer(self, service.learning)
        self.setWindowTitle("校园助手")
        self.setWindowIcon(school_icon())
        self.setObjectName("window")
        self.resize(1216, 827)
        self.setMinimumSize(842, 606)
        self.appearance = appearance()
        self.motion = preferences().value("motion", True, type=bool)
        apply_theme(self, self.appearance)
        QApplication.styleHints().colorSchemeChanged.connect(self.system_theme_changed)
        self.pages = QStackedWidget()
        self.campus_account = CampusAccountController(self)
        self.rail = self.sidebar()
        self.refresh_identity()
        self.body = QVBoxLayout()
        self.body.setSpacing(0)
        self.chat_header = self.header()
        self.body.addWidget(self.chat_header)
        self.inbox_header = QFrame(objectName="head")
        self.inbox_header.setFixedHeight(HEADER_HEIGHT)
        toolbar = QHBoxLayout(self.inbox_header)
        toolbar.setContentsMargins(24, 0, 20, 0)
        toolbar.addWidget(
            button(
                "list",
                "",
                "展开或收起侧栏  " + shortcut("B"),
                self.toggle_sidebar,
                color=MUTED,
                size=21,
            )
        )
        toolbar.addWidget(glyph("bell", ACCENT, 22))
        toolbar.addWidget(label("公文通", role="pageTitle"))
        toolbar.addStretch()
        toolbar.addWidget(
            button(
                "arrow-left",
                "返回聊天",
                "关闭收件箱，回到当前对话",
                self.close_notices,
                role="trace",
                color=MUTED,
                size=17,
            )
        )
        self.body.addWidget(self.inbox_header)
        self.body.addWidget(self.campus_account.banner)
        self.tray = None
        self.alert = button(
            "bell",
            "查看新推荐",
            "打开为我推荐",
            self.open_alert,
            role="noticeAlert",
            color=MUTED,
            size=16,
        )
        self.alert.hide()
        self.alert_timeout = QTimer(self, singleShot=True, interval=25_000)
        self.alert_timeout.timeout.connect(self.alert.hide)
        self.body.addWidget(self.alert)
        self.task_alerts = TaskAlerts(self)
        self.body.addWidget(self.task_alerts.banner)
        self.briefing = BriefingController(self)
        self.body.addWidget(self.briefing.banner)
        self.shuttle_alert = button(
            "bus",
            "荔园小巴",
            "打开实时地图",
            self.open_shuttle,
            role="noticeAlert",
            color=MUTED,
            size=16,
        )
        self.shuttle_alert.hide()
        self.shuttle_timeout = QTimer(self, singleShot=True, interval=60_000)
        self.shuttle_timeout.timeout.connect(self.shuttle_alert.hide)
        self.body.addWidget(self.shuttle_alert)
        self.booking_alert = button(
            "basketball",
            "体育场馆",
            "查看场馆",
            self.open_sports,
            role="noticeAlert",
            color=MUTED,
            size=16,
        )
        self.booking_alert.hide()
        self.body.addWidget(self.booking_alert)
        self.booking_poll = None
        self.booking_timer = QTimer(self, interval=15000)
        self.booking_timer.timeout.connect(self.check_bookings)
        self.booking_timer.start()
        self.shuttle = ShuttlePanel(service.shuttle)
        self.shuttle.hide()
        self.shuttle.sidebar.connect(self.toggle_sidebar)
        self.shuttle.dismissed.connect(self.close_shuttle)
        self.shuttle.waiting.connect(self.shuttle_badge.setVisible)
        self.shuttle.alert.connect(self.show_shuttle_alert)
        self.body.addWidget(self.shuttle, 1)
        self.sports = SportsPanel(service.sports)
        self.sports.identity_changed.connect(self.refresh_identity)
        self.sports.hide()
        self.sports.sidebar.connect(self.toggle_sidebar)
        self.sports.dismissed.connect(self.close_sports)
        self.payment_window = None
        self.sports.payment_requested.connect(self.open_payment)
        self.sports.account_requested.connect(lambda: self.campus_account.menu(self.sports.account))
        self.body.addWidget(self.sports, 1)
        self.content = QWidget()
        # 小窗口有多行草稿、提醒时，让整页滚动，卡片不挤占彼此的行高。
        self.content_view = QScrollArea()
        self.content_view.setFrameShape(QFrame.Shape.NoFrame)
        self.content_view.setMaximumWidth(988)
        self.content_view.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.content_view.setWidgetResizable(True)
        column = QVBoxLayout(self.content)
        column.setContentsMargins(28, 0, 25, 13)
        column.setSpacing(10)
        column.addWidget(self.pages, 3)
        self.status = label("", 13, MUTED)
        self.status.hide()
        column.addWidget(self.status)
        self.dock = QHBoxLayout()
        self.dock.setContentsMargins(43, 0, 43, 0)
        self.dock.addWidget(self.composer())
        column.addLayout(self.dock)
        self.starters = Starters(self.compose)
        column.addWidget(self.starters)
        self.dashboard = Dashboard()
        self.shuttle.waiting.connect(self.dashboard.shuttle_state)
        column.addWidget(self.dashboard)
        self.welcome_space = QWidget()
        column.addWidget(self.welcome_space, 2)
        footer = QHBoxLayout()
        footer.setSpacing(5)
        footer.addStretch()
        self.shield = glyph("shield-check", MUTED, 15)
        footer.addWidget(self.shield)
        self.privacy = label("", 12, MUTED)
        footer.addWidget(self.privacy)
        footer.addStretch()
        column.addLayout(footer)
        middle = QHBoxLayout()
        middle.setSpacing(0)
        middle.addStretch()
        self.content_view.setWidget(self.content)
        middle.addWidget(self.content_view, 50)
        middle.addStretch()
        self.notices = NoticePanel(service.notices)
        service.notices.allow_model(not self.local)
        service.mcp.allow(not self.local)
        self.notices.identity_changed.connect(self.refresh_identity)
        self.notices.unread_changed.connect(self.update_unread)
        self.notices.unread_changed.connect(self.dashboard.unread_changed)
        self.notices.alerts.connect(self.show_alert)
        self.notices.dismissed.connect(self.close_notices)
        self.notices.stopped.connect(self.notices_stopped)
        self.notices.account_requested.connect(
            lambda: self.campus_account.menu(self.notices.account_btn)
        )
        self.notices.hide()
        shadow(self.notices, 12, 3, 10)
        self.notice_dock = QVBoxLayout()
        self.notice_dock.setContentsMargins(0, 0, 0, 0)
        self.notice_dock.addWidget(self.notices)
        middle.addLayout(self.notice_dock)
        try:
            self.update_unread(self.service.notices.unread_count())
        except StorageError:
            self.notice_badge.hide()
        self.chat_area = QWidget()
        middle.setContentsMargins(0, 0, 0, 0)
        self.chat_area.setLayout(middle)
        self.body.addWidget(self.chat_area, 1)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(0)
        self.rail_host = QWidget()
        self.rail_host.setFixedWidth(self.rail.width())
        self.rail.setParent(self.rail_host)
        self.slide = QVariantAnimation(self, duration=190)
        self.slide.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.slide.valueChanged.connect(self.slide_rail)
        self.slide.finished.connect(self.finish_slide)
        self.rail_host.installEventFilter(self)
        row.addWidget(self.rail_host)
        self.central = QWidget()
        self.body.setContentsMargins(0, 0, 0, 0)
        self.central.setLayout(self.body)
        row.addWidget(self.central, 1)
        self.memory_shelf = MemoryShelf()
        self.memory_shelf.hide()
        self.memory_shelf.closeRequested.connect(self.close_shelves)
        self.memory_shelf.manageRequested.connect(self.show_memory)
        self.memory_shelf.changed.connect(self.memory_updated)
        row.addWidget(self.memory_shelf)
        self.external_shelf = ExternalShelf()
        self.external_shelf.hide()
        self.external_shelf.closeRequested.connect(self.close_shelves)
        self.external_shelf.changed.connect(self.refresh_external)
        row.addWidget(self.external_shelf)
        chats = self.history.list_chats()
        main = next((chat for chat in chats if chat.scope.main), None)
        if main:
            self.pages.addWidget(QWidget())
            self.chats.addItem(self.history_item(main))
            self.chats.setCurrentRow(0)
        else:
            self.new_chat(scope=MAIN)
        # 除主聊天外只加载标题。旧数据保持为独立会话。
        for chat in chats:
            if chat.scope.main:
                continue
            self.pages.addWidget(QWidget())
            self.chats.addItem(self.history_item(chat))
        self.filter_chats()
        for key, slot in (
            ("Ctrl+N", self.new_chat),
            ("Ctrl+,", self.preferences),
            ("Ctrl+L", self.focus_chat),
            ("Ctrl+B", self.toggle_sidebar),
            ("Ctrl+F", self.search_history),
        ):
            QShortcut(QKeySequence(key), self, activated=slot)
        # 旧资料归属已处理，桌面和两个业务面板都已就绪。
        self.campus_account.startup.start(0)
        self.task_alerts.refresh()
        self.briefing.start()

    @property
    def page(self) -> ChatPage:
        return self.pages.currentWidget()

    def refresh_identity(self):
        try:
            status = self.service.auth.account_status()
        except StorageError:
            self.identity_label.setText("账号状态未知")
            self.identity_hint.setText("稍后重试")
            return
        text = status.label or "游客模式"
        state = {
            AuthState.SIGNING_IN: "正在登录",
            AuthState.SIGNING_OUT: "正在退出",
            AuthState.VERIFYING: "等待验证",
            AuthState.RESTORING: "正在恢复连接",
            AuthState.EXPIRED: "请重新登录",
            AuthState.SAVED: "待恢复连接",
            AuthState.OFFLINE: "连接已暂停",
        }.get(status.state)
        if not state and status.connected:
            if CampusSystem.NOTICES in status.disconnected:
                state = "公文通未连接"
            elif CampusSystem.SPORTS in status.disconnected:
                state = "场馆未连接"
            else:
                state = "校园服务已连接"
        hint = state or "登录校园账号"
        self.identity_label.setText(text)
        self.identity_hint.setText(hint)
        self.account_btn.setAccessibleName(f"校园账号 · {text} · {hint}")
        self.account_btn.setToolTip(hint + " · 管理校园账号")

    def apply_workspace(self):
        """切换时让视图、草稿、工作记忆、订阅和待确认卡片随旧工作区一起退场。"""
        if self.history is self.service.history:
            return self
        self.closing = True
        self.task_alerts.close()
        self.briefing.close()
        self.booking_timer.stop()
        self.notices.stop_schedule()
        self.campus_account.shutdown()
        self.organizer.close()
        self.shuttle.shutdown()
        if self.tray:
            self.tray.hide()
        self._remember_drafts()
        window = Window(self.service, self.model, local=self.local)
        window._restore_drafts(self._drafts)
        window.restoreGeometry(self.saveGeometry())
        window.recall, window.extract = self.recall, self.extract
        QApplication.instance().campus_window = window
        window.show()
        self.hide()
        self.deleteLater()
        return window

    def _remember_drafts(self):
        """只在本次运行期间保留非临时草稿，按工作区和会话分别找回。"""
        drafts = []
        for i in range(self.pages.count()):
            page = self.pages.widget(i)
            if isinstance(page, ChatPage) and not page.temporary:
                text = self.editor.toPlainText() if page is self.page else page.draft
                if text:
                    drafts.append((page.chat_id, page.session.scope, text))
        self._drafts[self.workspace] = drafts

    def _restore_drafts(self, drafts):
        self._drafts = drafts
        for chat_id, scope, text in drafts.pop(self.workspace, ()):
            if chat_id:
                index = next(
                    (
                        i
                        for i in range(self.chats.count())
                        if self.chats.item(i).data(Qt.ItemDataRole.UserRole) == chat_id
                    ),
                    -1,
                )
                if index < 0 or not self.load_page(index):
                    continue
                page = self.pages.widget(index)
            elif scope.main:
                page = self.page
            else:
                page = ChatPage(self._chat_session(scope))
                self.pages.addWidget(page)
                self.chats.addItem(self.new_item(False, scope))
            page.draft = text
            if page is self.page:
                self.compose(text)

    def sidebar(self):
        rail = QFrame()
        rail.setObjectName("rail")
        rail.setFixedWidth(236)
        layout = QVBoxLayout(rail)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        brand = QFrame(objectName="brand")
        brand.setFixedHeight(HEADER_HEIGHT)
        masthead = QHBoxLayout(brand)
        masthead.setContentsMargins(19, 0, 12, 0)
        masthead.setSpacing(11)
        masthead.addWidget(school_badge(31))
        brand_name = QVBoxLayout()
        brand_name.setSpacing(1)
        brand_name.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        brand_name.addWidget(label("校园助手", 17, bold=True))
        masthead.addLayout(brand_name)
        masthead.addStretch()
        layout.addWidget(brand)
        column = QVBoxLayout()
        column.setContentsMargins(14, 16, 14, 10)
        column.setSpacing(3)
        self.rail_column = column
        layout.addLayout(column, 1)
        self.new_btn = button(
            "plus-bold",
            "新对话",
            "新建不关联任务的独立对话  " + shortcut("N"),
            self.new_chat,
            role="newChat",
            color="white",
            size=17,
        )
        key_layout = QHBoxLayout(self.new_btn)
        key_layout.setContentsMargins(0, 0, 12, 0)
        key_layout.addStretch()
        keycap = label(shortcut("N"), 12, role="shortcut")
        keycap.setFixedHeight(22)
        key_layout.addWidget(keycap)
        column.addWidget(self.new_btn)
        column.addSpacing(8)

        def nav(symbol, name, tip, slot):
            return button(symbol, name, tip, slot, role="nav", color=MUTED, size=19)

        def badge(control, text, role="badge"):
            line = QHBoxLayout(control)
            line.setContentsMargins(0, 0, 10, 0)
            line.addStretch()
            item = label(text, 12, bold=True, role=role)
            item.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            item.setFixedHeight(22)
            item.setMinimumWidth(23)
            item.setAlignment(Qt.AlignmentFlag.AlignCenter)
            line.addWidget(item)
            return item

        self.overview_btn = nav(
            "house", "今天", "查看每日简报、待办与校园动态", self.open_overview
        )
        self.home_btn = nav("chat-circle", "主聊天", "打开长期主聊天", self.open_main)
        self.topic_btn = nav("folder", "专题", "打开专题会话或新建专题", self.topic_menu)
        self.topic_count = badge(self.topic_btn, str(len(self.topics)), "counter")
        self.topic_count.setVisible(bool(self.topics))
        self.notice_btn = nav("bell", "公文通", "打开深大公文通收件箱", self.toggle_notices)
        self.notice_badge = badge(self.notice_btn, "0", "unread")
        self.shuttle_btn = nav("bus", "荔园小巴", "查看实时地图和到站提醒", self.open_shuttle)
        self.shuttle_badge = badge(self.shuttle_btn, "等车中")
        self.shuttle_badge.hide()
        self.sports_btn = nav(
            "basketball", "体育场馆", "查看场馆、开放日期与场地余量", self.open_sports
        )
        self.tasks_btn = nav(
            "check-circle", "待办", "查看当前范围内的任务和进展", self.show_tasks
        )
        self.task_badge = badge(self.tasks_btn, "", "counter")
        self.task_badge.setToolTip("待处理的提醒")
        self.task_badge.hide()
        self.memory_btn = nav(
            "brain", "个人记忆", "快速查看与管理个人记忆", self.toggle_memory
        )
        self.memory_badge = badge(self.memory_btn, "")
        self.memory_badge.hide()
        for control in (self.overview_btn, self.tasks_btn, self.memory_btn):
            column.addWidget(control)
        self.service_btn = nav("map-pin", "校园服务", "展开或收起校园服务", self.toggle_services)
        self.service_btn.setCheckable(True)
        self.service_btn.setChecked(True)
        self.service_btn.setAccessibleName("展开或收起校园服务")
        self.service_arrow = badge(self.service_btn, "", "serviceArrow")
        self.service_arrow.setProperty("glyph", ["caret-down", MUTED, 14])
        self.service_arrow.setPixmap(icon("caret-down").pixmap(14, 14))
        column.addWidget(self.service_btn)
        for control in (self.notice_btn, self.shuttle_btn, self.sports_btn):
            control.setProperty("nested", True)
            control.setIcon(QIcon())
            column.addWidget(control)
        self.external_btn = nav(
            "puzzle-piece", "外部工具", "开启或关闭第三方服务", self.external_tools
        )
        self.external_badge = badge(self.external_btn, "", "counter")
        self.external_badge.setToolTip("已开启的服务")
        self.refresh_external()
        column.addWidget(self.external_btn)
        column.addSpacing(8)
        recent = QHBoxLayout()
        recent.setContentsMargins(0, 2, 0, 0)
        recent.setSpacing(4)
        self.history_label = label("历史会话", 12, "secondary", bold=True)
        self.history_label.setContentsMargins(12, 0, 0, 0)
        recent.addWidget(self.history_label, 1)
        column.addLayout(recent)
        self.search = LineEdit()
        self.search.setObjectName("historySearch")
        self.search.setPlaceholderText("搜索对话标题")
        self.search.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.search.setClearButtonEnabled(True)
        self.search.setAccessibleName("搜索对话标题")
        self.search.textChanged.connect(self.filter_chats)
        self.search.returnPressed.connect(self.open_result)
        self.search.installEventFilter(self)
        self.search.hide()
        recent.addWidget(self.search, 1)
        self.search_btn = button(
            "magnifying-glass", "", "搜索对话标题  " + shortcut("F"),
            self.search_history, role="railAction", color=MUTED, size=15,
        )
        self.search_btn.setAccessibleName("搜索")
        recent.addWidget(self.search_btn)
        for item in (self.home_btn, self.topic_btn):
            item.setProperty("pinned", True)
            item.setIconSize(QSize(16, 16))
            column.addWidget(item)
        self.no_history = label("暂无其他对话", 12, MUTED)
        self.no_history.setContentsMargins(10, 4, 0, 0)
        column.addWidget(self.no_history)
        self.chats = QListWidget(objectName="historyList")
        self.chats.setAccessibleName("对话历史")
        self.chats.setIconSize(QSize(15, 15))
        self.chats.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.chats.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.chats.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.chats.customContextMenuRequested.connect(self.history_menu)
        self.chats.currentRowChanged.connect(self.switch)
        self.chats.itemClicked.connect(lambda _: self.focus_chat())
        column.addWidget(self.chats, 1)
        column.addWidget(QFrame(objectName="line"))
        column.addSpacing(6)
        account = QHBoxLayout()
        account.setSpacing(2)
        account.setContentsMargins(0, 0, 0, 0)
        self.account_btn = QPushButton(objectName="nav")
        self.account_btn.setAccessibleName("校园账号")
        self.account_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account_btn.clicked.connect(lambda: self.campus_account.menu(self.account_btn))
        identity = QHBoxLayout(self.account_btn)
        identity.setContentsMargins(6, 0, 3, 0)
        identity.setSpacing(6)
        identity.addWidget(avatar("student", 32))
        profile = QVBoxLayout()
        profile.setSpacing(1)
        profile.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.identity_label = label("游客模式", 13, bold=True)
        self.identity_hint = label("", 11, MUTED)
        profile.addWidget(self.identity_label)
        profile.addWidget(self.identity_hint)
        identity.addLayout(profile, 1)
        self.account_btn.setFixedHeight(46)
        identity.addWidget(glyph("caret-down", MUTED, 14))
        account.addWidget(self.account_btn, 1)
        self.settings_btn = button(
            "gear", "", "偏好设置  " + shortcut(","), self.preferences,
            role="railAction", color=MUTED, size=17,
        )
        self.settings_btn.setAccessibleName("设置")
        account.addWidget(self.settings_btn)
        column.addLayout(account)
        return rail

    def toggle_services(self, expanded):
        for item in (self.notice_btn, self.shuttle_btn, self.sports_btn):
            item.setVisible(expanded)
        caret = "caret-down" if expanded else "caret-right"
        self.service_arrow.setProperty("glyph", [caret, MUTED, 14])
        self.service_arrow.setPixmap(icon(caret).pixmap(14, 14))

    @property
    def shelf(self):
        """右侧一次只展开一个面板。"""
        return next(
            (s for s in (self.memory_shelf, self.external_shelf) if not s.isHidden()), None
        )

    def open_shelf(self, shelf):
        self.close_shuttle()
        self.close_sports()
        self.close_notices()
        self.close_search()
        self.close_shelves()
        self.fit_chrome(opening=shelf)
        shelf.show()
        self.update_navigation()
        shelf.close_button.setFocus()

    def close_shelves(self):
        shelf = self.shelf
        if shelf is None:
            return
        shelf.hide()
        if shelf is self.memory_shelf:
            shelf.reload(None)
        self.fit_chrome()
        self.update_navigation()
        self.editor.setFocus()

    def external_tools(self):
        if self.shelf is self.external_shelf:
            self.close_shelves()
            return
        self.external_shelf.reload(self.service.mcp)
        self.open_shelf(self.external_shelf)

    def refresh_external(self):
        count = len(self.service.mcp.active)
        self.external_badge.setText(str(count))
        self.external_badge.setVisible(count > 0)
        self.external_btn.setAccessibleName(f"外部工具，已开启 {count} 个服务")

    def update_unread(self, count):
        self.notice_badge.setText(str(count))
        self.notice_badge.setVisible(count > 0)
        self.notice_btn.setAccessibleName(f"公文通，{count} 条未读")
        self.notice_btn.setToolTip(f"深大公文通 · {count} 条未读")

    def show_alert(self, count, native):
        if self.closing or self.service.history is not self.history or self.service.auth.changing:
            return
        text = f"公文通有 {count} 条新推荐"
        self.alert.setText(f"  {text}   ·   点击查看")
        self.alert.setAccessibleName(text)
        self.alert.show()
        if self.isActiveWindow():
            self.alert_timeout.start()
        if native:
            self.native_alert("校园助手", text, self.open_alert)

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and hasattr(self, "briefing"):
            if self.isActiveWindow() and not self.closing:
                self.notices.catch_up()
            # 窗口在后台时仍接收新提醒，回到应用后再计算横幅展示时间。
            for banner, timer in (
                (self.alert, self.alert_timeout),
                (self.task_alerts.banner, self.task_alerts.timeout),
                (self.briefing.banner, self.briefing.timeout),
            ):
                if self.isActiveWindow() and not banner.isHidden():
                    timer.start()
                else:
                    timer.stop()

    def native_alert(self, title, text, open_page):
        if QSystemTrayIcon.isSystemTrayAvailable() and QSystemTrayIcon.supportsMessages():
            if not self.tray:
                self.tray = QSystemTrayIcon(self.windowIcon(), self)
                self.tray.messageClicked.connect(lambda: self._open_notification())
                self.tray.show()
            self._open_notification = open_page
            self.tray.showMessage(title, text, QSystemTrayIcon.MessageIcon.Information)

    def show_shuttle_alert(self, text):
        if self.closing:
            return
        self.shuttle_alert.setText(f"  荔园小巴  ·  {text}")
        self.shuttle_alert.setAccessibleName(text)
        self.shuttle_alert.show()
        self.shuttle_timeout.start()
        self.native_alert("荔园小巴", text, self.open_shuttle)

    def check_bookings(self):
        if self.closing:
            return
        if self.booking_poll is None:
            self.booking_poll = self.service.sports.bookings.poll()
        if self.booking_poll and self.booking_poll.done():
            done, self.booking_poll = self.booking_poll, None
            try:
                alerts = done.result()
            except Exception:
                return  # 下次轮询再核实，无法核对校方状态时不发错误提醒。
            if alerts:
                text = "场馆预约即将开始  ·  " + "，".join(alerts)
                self.booking_alert.setText(text)
                self.booking_alert.show()
                self.native_alert("体育场馆", text, self.open_sports)

    def open_payment(self, reference):
        if self.closing or not reference:
            return
        if self.payment_window:
            self.payment_window.raise_()
            self.payment_window.activateWindow()
            return
        from app.desktop.payment import PaymentDialog

        dialog = PaymentDialog(self, self.service.sports.bookings, reference)
        self.payment_window = dialog

        def finished():
            self.payment_window = None
            dialog.deleteLater()
            if not self.closing:
                self.refresh()

        dialog.finished.connect(finished)
        dialog.open()

    def open_sports(self, *, sport="", query=None, orders=False):
        self.booking_alert.hide()
        if self.closing or not self.sports.isHidden():
            return
        self.close_shelves()
        self.close_search()
        self.close_notices()
        self.close_shuttle()
        self.sports.open_page(sport=sport, query=query, orders=orders)
        self.fit_chrome()
        self.sports.setFocus()
        self.update_navigation()

    def close_sports(self):
        if self.sports.isHidden():
            return
        self.sports.leave()
        self.fit_chrome()
        self.update_navigation()
        self.editor.setFocus()

    def open_shuttle(self, *, trip=None):
        if self.closing:
            return
        self.shuttle_alert.hide()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if not self.shuttle.isHidden():
            return
        self.close_shelves()
        self.close_search()
        self.close_notices()
        self.close_sports()
        self.shuttle.open_page()
        if trip:
            self.shuttle.prefill(trip)
        self.fit_chrome()
        self.shuttle.setFocus()
        self.update_navigation()

    def close_shuttle(self):
        if self.shuttle.isHidden():
            return
        self.shuttle.leave()
        self.fit_chrome()
        self.update_navigation()
        self.editor.setFocus()

    def open_alert(self):
        if self.closing:
            return
        self.alert.hide()
        if self.isMinimized():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if self.notices.isHidden():
            self.toggle_notices()
        self.notices.show_recommended()

    def open_inbox(self):
        if self.notices.isHidden():
            self.toggle_notices()

    def toggle_notices(self, *, refresh=True):
        self.close_shelves()
        self.close_sports()
        self.close_shuttle()
        if not self.notices.isHidden():
            self.close_notices()
            return
        self.close_search()
        self.notices.show()
        self.fit_chrome()
        if refresh:
            self.campus_account.ensure_services()
            self.notices.open_inbox()
        self.update_navigation()

    def close_notices(self):
        if self.notices.isHidden():
            return
        self.notices.hide()
        # 收起侧栏后，主聊天仍要复用本次登录。仅取消尚未完成的交互式登录。
        self.campus_account.dismiss(self.notices)
        self.notices.return_to_list()
        self.fit_chrome()
        self.update_navigation()
        self.editor.setFocus()

    def notices_stopped(self):
        if self.closing and self.worker is None:
            self.close()

    def update_navigation(self):
        active = not self.notices.isHidden()
        shuttle = not self.shuttle.isHidden()
        sports = not self.sports.isHidden()
        chatting = self.shelf is None and not (active or shuttle or sports)
        overview = self.page.currentIndex() == 2
        main = self.page.session.scope.main and chatting and not overview
        for btn, symbol, selected in (
            (self.overview_btn, "house", overview and chatting),
            (self.memory_btn, "brain", not self.memory_shelf.isHidden()),
            (self.external_btn, "puzzle-piece", not self.external_shelf.isHidden()),
            (self.home_btn, "chat-circle", main),
            (
                self.topic_btn,
                "folder",
                bool(self.page.session.scope.topic_id) and chatting,
            ),
            (self.notice_btn, "bell", active),
            (self.shuttle_btn, "bus", shuttle),
            (self.sports_btn, "basketball", sports),
        ):
            btn.setProperty("active", selected)
            if not btn.property("nested"):
                btn.setIcon(icon(symbol, ACCENT if selected else MUTED))
            btn.style().unpolish(btn)
            btn.style().polish(btn)

    def focus_chat(self):
        self.close_sports()
        self.close_shuttle()
        self.close_shelves()
        if self.content.isHidden():
            self.close_notices()
        self.close_search()

    def search_history(self):
        self.slide.stop()
        self.rail.show()
        self.slide_rail(self.rail.width())
        if self.search.isVisible():
            self.close_search()
            return
        self.history_label.hide()
        self.search_btn.setText("取消")
        self.search_btn.setIcon(QIcon())
        self.search_btn.setAccessibleName("结束搜索")
        self.search_btn.setToolTip("结束搜索  Esc")
        self.search.show()
        self.search.setFocus()
        self.search.selectAll()

    def close_search(self):
        if not self.search.isHidden():
            self.search.clear()
            self.search.hide()
            self.history_label.show()
            self.search_btn.setText("")
            self.search_btn.setIcon(icon("magnifying-glass", MUTED))
            self.search_btn.setAccessibleName("搜索")
            self.search_btn.setToolTip("搜索对话标题  " + shortcut("F"))
        self.editor.setFocus()

    def filter_chats(self):
        # 只过滤已加载的标题。保留列表行号与会话页之间的一一对应。
        term = self.search.text().strip().casefold()
        found = False
        for i in range(self.chats.count()):
            item = self.chats.item(i)
            main = item.data(Qt.ItemDataRole.UserRole + 1).main
            visible = not main and term in item.text().casefold()
            item.setHidden(not visible)
            found |= visible
        self.no_history.setText("没有匹配的对话" if term else "暂无其他对话")
        self.no_history.setVisible(not found)

    def history_menu(self, pos):
        item = self.chats.itemAt(pos)
        if not item or self.worker:
            return

        def show_chat():
            self.chats.setCurrentItem(item)
            self.focus_chat()

        menu = Menu(self.chats)
        menu.item("打开对话", "chat-circle", show_chat)
        menu.item("复制标题", "copy", lambda: QApplication.clipboard().setText(item.text()))
        menu.open_at(self.chats.viewport().mapToGlobal(pos))

    def open_result(self):
        if self.worker:
            return
        for i in range(self.chats.count()):
            if not self.chats.item(i).isHidden():
                self.chats.setCurrentRow(i)
                self.focus_chat()
                return

    def header(self):
        head = QFrame(objectName="head")
        head.setFixedHeight(HEADER_HEIGHT)
        row = QHBoxLayout(head)
        row.setContentsMargins(24, 0, 20, 0)
        row.setSpacing(5)
        row.addWidget(
            button(
                "list",
                "",
                "展开或收起侧栏  " + shortcut("B"),
                self.toggle_sidebar,
                color=MUTED,
                size=21,
            )
        )
        self.location = label("", role="pageTitle")
        row.addWidget(self.location)
        row.addSpacing(6)
        self.engine_state = label("", 13, role="modelState")
        self.engine_state.setFixedHeight(25)
        row.addWidget(self.engine_state)
        row.addStretch()
        self.share_btn = button(
            "share-network", "分享", "预览并复制已加载的问答", self.share_chat,
            role="headAction", color=MUTED, size=17,
        )
        row.addWidget(self.share_btn)
        self.more = button(
            "dots-three-bold", "", "目录、运行记录和对话管理", self.chat_menu,
            role="headAction", color=MUTED, size=20,
        )
        self.more.setAccessibleName("更多")
        row.addWidget(self.more)
        self.return_main = button(
            "arrow-left", "返回主聊天", "回到主聊天，保留草稿", self.open_main,
            role="trace", color=MUTED, size=17,
        )
        row.addWidget(self.return_main)
        return head

    def jump_menu(self):
        menu = Menu(self)
        for i in range(self.page.feed.count()):
            item = self.page.feed.itemAt(i).widget()
            if not item:
                continue
            if hasattr(item, "mark") and item.mark.isChecked():
                title, symbol = item.text, "bookmark-fill"
            elif hasattr(item, "question") and not isinstance(item, ReplyRow):
                title, symbol = item.question, "chat-circle"
            else:
                continue
            title = menu.fontMetrics().elidedText(
                " ".join(title.split()), Qt.TextElideMode.ElideRight, 320
            )
            menu.item(
                title.replace("&", "&&"),
                symbol,
                lambda checked=False, target=item: self.page.scroll.ensureWidgetVisible(
                    target, 0, 14
                ),
            )
        if not menu.actions():
            menu.addAction("发送消息后可在这里跳转").setEnabled(False)
        menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))
        menu.deleteLater()

    def share_chat(self):
        self.share_text(self.page.transcript())

    def share_text(self, text):
        if not text:
            QMessageBox.information(
                self, "分享预览", "当前没有可分享的问答。本地命令和本机回执不会自动加入分享内容。"
            )
            return
        panel = dialogs.Panel(self, "分享预览", "share-network")
        panel.info("仅包含所选回复或当前已加载的对话。请检查隐私信息，可以先编辑再复制。")
        view = PlainEdit()
        view.setObjectName("record")
        view.setPlainText(text)
        view.setMinimumSize(460, 260)
        panel.body.addWidget(view)
        panel.buttons("复制文本")
        if panel.exec() == QDialog.DialogCode.Accepted:
            QApplication.clipboard().setText(view.toPlainText())
        panel.deleteLater()

    def attach(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "将文本文件插入草稿", "", "文本或 Markdown (*.txt *.md *.markdown)"
        )
        if not path:
            return
        try:
            with Path(path).open("r", encoding="utf-8-sig") as file:
                text = file.read(50001)
        except (UnicodeError, OSError):
            QMessageBox.warning(self, "未能读取", "请选择 UTF-8 文本文件。")
            return
        if len(text) > 50000 or not text.strip():
            QMessageBox.information(self, "请检查内容", "请选取非空、五万字以内的文本文件。")
            return
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.insertPlainText(
            ("\n\n" if self.editor.toPlainText() else "")
            + "文件内容 · "
            + Path(path).name
            + "\n"
            + text
        )
        self.editor.setFocus()
        self.status.setText("文件内容已放入草稿。发送前请检查其中的个人信息。")
        self.status.show()

    def composer(self):
        self.box = QFrame(objectName="composer")
        shadow(self.box, 24, 4, 16)
        stack = QVBoxLayout(self.box)
        stack.setContentsMargins(0, 0, 0, 0)
        stack.setSpacing(0)
        self.editor = Editor()
        self.editor.setAccessibleName("输入消息")
        self.editor.setTabChangesFocus(True)
        self.editor.submit.connect(self.submit)
        self.editor.textChanged.connect(self.can_send)
        self.editor.installEventFilter(self)
        pad = QVBoxLayout()
        pad.setContentsMargins(15, 13, 15, 3)
        pad.addWidget(self.editor)
        stack.addLayout(pad)
        bar = QFrame(objectName="toolBar")
        tools = QHBoxLayout(bar)
        tools.setContentsMargins(12, 4, 12, 10)
        tools.setSpacing(7)
        self.commands = button(
            "terminal",
            "本地命令",
            "选择一条本机命令",
            self.command_menu,
            role="commands",
            color=MUTED,
            size=17,
        )
        self.attachment = button(
            "paperclip",
            "",
            "将文本文件插入草稿，确认发送后模型才会收到",
            self.attach,
            color=MUTED,
            size=21,
        )
        tools.addWidget(self.attachment)
        tools.addWidget(self.commands)
        self.mode = button(
            "sparkle",
            "模型",
            "选择对话模式",
            self.model_menu,
            role="model",
            color=MUTED,
            size=18,
        )
        self.mode.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        arrow = QHBoxLayout(self.mode)
        arrow.setContentsMargins(0, 0, 9, 0)
        arrow.addStretch()
        arrow.addWidget(glyph("caret-down", MUTED, 14))
        tools.addWidget(self.mode)
        tools.addStretch()
        self.count = label("", 12, MUTED)
        self.count.setToolTip("只在本机压缩较早问答，原文仍可向上翻阅。")
        tools.addWidget(self.count)
        self.send = button(
            "arrow-up-bold", "", "发送消息  Enter", self.submit, role="send", color="white", size=21
        )
        self.stop = button(
            "stop-fill", "", "停止生成", self.stop_stream, role="send", color="white"
        )
        self.skip = button(
            "fast-forward-fill",
            "",
            "立即显示完整回复",
            lambda: self.page.show_all(),
            role="send",
            color="white",
        )
        self.stop.hide()
        self.skip.hide()
        for action in (self.send, self.stop, self.skip):
            action.setFixedSize(36, 36)
            tools.addWidget(action)
        stack.addWidget(bar)
        return self.box

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_chrome()

    def fit_chrome(self, *, opening=None):
        room = self.width() - self.rail_host.width()
        self.engine_state.setVisible(room >= 794 and bool(self.engine_state.property("busy")))
        shelf = opening or self.shelf
        full_shelf = bool(shelf) and room < 940
        if shelf:
            width = room if full_shelf else min(395, max(348, int(room * 0.30)))
            shelf.setFixedWidth(width)
            room -= width
        self.central.setVisible(not full_shelf)
        opened = not self.notices.isHidden()
        narrow = opened and room < 960
        service_page = not self.shuttle.isHidden() or not self.sports.isHidden()
        self.chat_area.setVisible(not service_page)
        self.chat_header.setVisible(not narrow and not service_page)
        self.inbox_header.setVisible(narrow)
        self.content.setVisible(not narrow and not service_page)
        self.content_view.setVisible(not narrow and not service_page)
        if opened:
            width = min(400, max(348, int(room * 0.34)))
            self.notices.setFixedWidth(room - 38 if narrow else width)
            self.notice_dock.setContentsMargins(19 if narrow else 0, 12, 19 if narrow else 14, 14)
            room -= width + 14
        else:
            self.notice_dock.setContentsMargins(0, 0, 0, 0)
        welcome = not self.starters.isHidden()
        compact = welcome and self.height() < 680
        self.content.layout().setSpacing(5 if compact else 10)
        self.pages.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Ignored if welcome else QSizePolicy.Policy.Expanding,
        )
        self.pages.setMinimumHeight(68 if compact else 86 if welcome else 0)
        margins = self.content.layout().contentsMargins()
        usable = min(room, self.content_view.maximumWidth()) - margins.left() - margins.right()
        inset = max(0, (usable - 760) // 2)
        self.dock.setContentsMargins(inset, 0, inset, 0)
        if isinstance(self.page, ChatPage):
            self.page.fit(inset)
        if (
            welcome
            and isinstance(self.page, ChatPage)
            and isinstance(self.page.currentWidget(), Welcome)
        ):
            self.page.currentWidget().fit()
        show_privacy = welcome or self.local or getattr(self.page, "temporary", False)
        self.privacy.setVisible(show_privacy)
        self.shield.setVisible(show_privacy)
        self.starters.setContentsMargins(inset, 0, inset, 0)
        self.starters.fit(usable)
        self.dashboard.setContentsMargins(inset, 0, inset, 0)
        self.welcome_space.setVisible(welcome)
        if not welcome:
            self.dashboard.hide()
        self.count.setVisible(room >= 725)
        self.attachment.setVisible(not self.local)

    def model_state(self, busy):
        name = "本地模式" if self.local else self.model
        short = self.engine_state.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 116)
        state = "处理中" if busy else "已就绪" if self.local else "已配置"
        self.engine_state.setText(f"{short}  ·  {state}" if busy else short)
        if self.engine_state.property("busy") != busy:
            self.engine_state.setProperty("busy", busy)
            self.engine_state.style().unpolish(self.engine_state)
            self.engine_state.style().polish(self.engine_state)
        self.engine_state.setToolTip(tip_text(f"{name} · {state}"))
        room = self.width() - self.rail_host.width()
        self.engine_state.setVisible(room >= 794 and busy)

    def eventFilter(self, obj, event):
        if obj is getattr(self, "rail_host", None) and event.type() == QEvent.Type.Resize:
            self.rail.resize(self.rail.width(), event.size().height())
            compact = event.size().height() < 680
            if self.rail.property("compact") != compact:
                self.rail.setProperty("compact", compact)
                self.rail_column.setContentsMargins(14, 10 if compact else 16, 14, 8 if compact else 10)
                self.rail_column.setSpacing(1 if compact else 3)
                for control in self.rail.findChildren(QPushButton, "nav"):
                    control.style().unpolish(control)
                    control.style().polish(control)
        if (
            obj is getattr(self, "search", None)
            and event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Escape
        ):
            self.close_search()
            return True
        if obj is getattr(self, "editor", None) and event.type() in (
            QEvent.Type.FocusIn,
            QEvent.Type.FocusOut,
        ):
            self.box.setProperty("active", event.type() == QEvent.Type.FocusIn)
            self.box.style().unpolish(self.box)
            self.box.style().polish(self.box)
        return super().eventFilter(obj, event)

    def slide_rail(self, width):
        self.rail_host.setFixedWidth(width)
        self.rail.move(width - self.rail.width(), 0)
        self.fit_chrome()

    def finish_slide(self):
        self.rail.setVisible(self.rail_host.width() > 0)
        self.fit_chrome()

    def toggle_sidebar(self):
        if not self.search.isHidden():
            self.close_search()
        opening = (
            self.rail.isHidden()
            if self.slide.state() == QVariantAnimation.State.Stopped
            else self.slide.endValue() == 0
        )
        self.slide.stop()
        self.rail.show()
        end = self.rail.width() if opening else 0
        if not self.motion:
            self.slide_rail(end)
            self.finish_slide()
            return
        self.slide.setStartValue(self.rail_host.width())
        self.slide.setEndValue(end)
        self.slide.start()

    def location_name(self, scope):
        if scope.main:
            return "主聊天"
        return self.topics.get(scope.topic_id, "独立对话")

    def history_item(self, chat):
        item = self.new_item(False, chat.scope)
        item.setData(Qt.ItemDataRole.UserRole, chat.id)
        item.setText(self.chat_title(chat.title, chat.scope))
        item.setToolTip(tip_text(item.text()))
        return item

    def chat_title(self, title, scope):
        if scope.main:
            return "主聊天"
        if scope.topic_id is not None:
            return f"{self.location_name(scope)} · {title}"
        return title

    def open_overview(self):
        if self.worker:
            return
        self.open_main()
        if not self.page.session.scope.main:
            return
        if self.page.count() < 3:
            self.page.addWidget(Welcome())
        self.page.setCurrentIndex(2)
        self.refresh()
        self.editor.setFocus()

    def open_main(self):
        self.focus_chat()
        for i in range(self.chats.count()):
            if self.chats.item(i).data(Qt.ItemDataRole.UserRole + 1).main:
                self.chats.setCurrentRow(i)
                if self.page.currentIndex() == 2:
                    self.page.setCurrentIndex(1 if self.page.feed.count() > 2 else 0)
                    self.refresh()
                return
        self.new_chat(scope=MAIN)

    def topic_menu(self):
        menu = Menu(self)
        menu.item("新建专题…", "folder-plus", self.create_topic)
        if self.topics:
            menu.addSeparator()
        for key, name in self.topics.items():
            group = menu.group(name)
            group.item(
                "新建专题对话",
                "plus",
                lambda checked=False, k=key: self.new_chat(scope=ChatScope(topic_id=k)),
            )
            for i in range(self.chats.count()):
                item = self.chats.item(i)
                if item.data(Qt.ItemDataRole.UserRole + 1).topic_id == key:
                    group.item(
                        item.text().replace("&", "&&"),
                        "chat-circle",
                        lambda checked=False, j=i: self.chats.setCurrentRow(j),
                    )
        menu.exec(self.topic_btn.mapToGlobal(self.topic_btn.rect().bottomLeft()))
        menu.deleteLater()

    def create_topic(self):
        name, ok = QInputDialog.getText(self, "新建专题", "专题名称，例如「论文」或「机器学习」")
        if not ok:
            return
        try:
            topic = self.history.create_topic(name)
        except ValueError as exc:
            QMessageBox.warning(self, "无法新建专题", str(exc))
        except StorageError:
            QMessageBox.warning(self, "无法新建专题", "请稍后重试。")
        else:
            self.topics[topic.id] = topic.name
            self.new_chat(scope=ChatScope(topic_id=topic.id))

    def assign_topic(self, key):
        if self.worker or self.page.temporary or not self.page.session.scope.independent:
            return
        try:
            scope = self.page.session.assign_topic(key)
        except (ValueError, StorageError):
            QMessageBox.warning(self, "无法归入专题", "会话或专题已变化，请重新打开。")
            return
        item = self.chats.currentItem()
        item.setData(Qt.ItemDataRole.UserRole + 1, scope)
        item.setText(self.chat_title(item.text(), scope))
        item.setToolTip(tip_text(item.text()))
        self.refresh()

    def show_tasks(self, *, selected=None):
        if self.worker or not self.page.session.board:
            return
        try:
            dialog = TaskPanel(self, selected=selected)
            if selected is not None and not dialog.task:
                QMessageBox.information(self, "待办已变化", "这项待办已移出当前列表。")
            else:
                dialog.exec()
            dialog.deleteLater()
            self.refresh()
            self.task_alerts.refresh()
        except StorageError:
            QMessageBox.warning(self, "读取失败", "暂时无法打开本机任务。")

    def _chat_session(self, scope, *, temporary=False):
        return self.service.session(scope, temporary=temporary)

    def new_chat(self, *, temporary=False, scope=INDEPENDENT):
        if self.worker:
            return
        self.close_shuttle()
        self.close_shelves()
        if self.content.isHidden():
            self.close_notices()
        if not self.search.isHidden():
            self.close_search()
        if temporary:
            scope = INDEPENDENT
        if (
            self.pages.count()
            and isinstance(self.page, ChatPage)
            and self.page.temporary == temporary
            and self.page.session.scope == scope
            and self.page.currentIndex() == 0
            and not self.editor.toPlainText()
        ):
            self.editor.setFocus()
            return
        page = ChatPage(
            self._chat_session(scope, temporary=temporary),
            temporary=temporary,
        )
        self.pages.addWidget(page)
        self.chats.addItem(self.new_item(temporary, scope))
        self.chats.setCurrentRow(self.pages.count() - 1)

    def new_item(self, temporary, scope=INDEPENDENT):
        title = "临时对话" if temporary else self.chat_title("新对话", scope)
        item = QListWidgetItem(icon("clock", MUTED) if temporary else QIcon(), title)
        item.setData(Qt.ItemDataRole.UserRole + 1, scope)
        return item

    def load_page(self, index):
        placeholder = self.pages.widget(index)
        if isinstance(placeholder, ChatPage):
            return True
        chat_id = self.chats.item(index).data(Qt.ItemDataRole.UserRole)
        try:
            turns, more = self.history.read(chat_id)
        except StorageError:
            QMessageBox.warning(self, "读取失败", "暂时无法读取这段对话，请稍后再试。")
            return False
        if not turns:
            QMessageBox.warning(self, "对话不存在", "这段对话已被删除，请重新打开应用。")
            return False
        scope = self.chats.item(index).data(Qt.ItemDataRole.UserRole + 1)
        page = ChatPage(self._chat_session(scope), chat_id=chat_id)
        page.older.clicked.connect(lambda: self.load_older(page))
        try:
            page.prepend(turns, more)
        except (StorageError, LookupError, ValueError):
            page.deleteLater()
            QMessageBox.warning(self, "读取失败", "无法恢复这段对话的上下文，请重新打开。")
            return False
        self.pages.removeWidget(placeholder)
        placeholder.deleteLater()
        self.pages.insertWidget(index, page)
        return True

    def load_older(self, page):
        try:
            turns, more = self.history.read(page.chat_id, before=page.oldest_id)
            page.prepend(turns, more)
        except StorageError:
            QMessageBox.warning(self, "读取失败", "未能加载更早的消息，请稍后再试。")

    def switch(self, index):
        if index < 0 or self.worker:
            return
        self.close_shuttle()
        self.close_shelves()
        if self.content.isHidden():
            self.close_notices()
        if not self.load_page(index):
            self.chats.blockSignals(True)
            self.chats.setCurrentRow(self.pages.currentIndex())
            self.chats.blockSignals(False)
            return
        if isinstance(self.page, ChatPage):
            self.page.draft = self.editor.toPlainText()
        self.pages.setCurrentIndex(index)
        self.compose(self.page.draft)
        self.refresh()

    def refresh(self):
        self.status.hide()
        scope = self.page.session.scope
        self.starters.set_local(self.local)
        self.starters.setVisible(self.page.currentIndex() != 1)
        if isinstance(self.page.currentWidget(), Welcome):
            self.page.currentWidget().reload()
        self.filter_chats()
        self.update_navigation()
        self.topic_count.setText(str(len(self.topics)))
        self.topic_count.setToolTip("已创建的专题数")
        self.topic_count.setVisible(bool(self.topics))
        overview = self.page.currentIndex() == 2
        self.return_main.setVisible(overview)
        self.location.setVisible(not overview)
        header_style = "todayHeader" if overview else "head"
        if self.chat_header.objectName() != header_style:
            self.chat_header.setObjectName(header_style)
            self.chat_header.style().unpolish(self.chat_header)
            self.chat_header.style().polish(self.chat_header)
        self.more.setVisible(not overview)
        has_messages = self.page.currentIndex() == 1
        self.share_btn.setVisible(has_messages)
        self.commands.setVisible(self.local)
        self.share_btn.setEnabled(has_messages and not self.worker)
        self.page.model = None if self.local else self.model
        self.fit_chrome()
        name = (
            "今日概览"
            if self.page.currentIndex() == 2
            else "临时对话"
            if self.page.temporary
            else self.location_name(scope)
        )
        self.location.setToolTip(tip_text(name))
        self.location.setText(
            self.location.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 142)
        )
        self.tasks_btn.setEnabled(self.page.session.board is not None)
        self.briefing.update_text()
        if not scope.main:
            self.task_alerts.banner.hide()
        self.task_badge.setVisible(
            self.tasks_btn.isEnabled() and self.task_badge.text() not in ("", "0")
        )
        self.tasks_btn.setToolTip(
            "在主聊天或专题中管理任务" if not self.page.session.board else "查看任务与进展"
        )
        model = "本地模式" if self.local else self.model
        self.mode.setText(
            "  " + self.mode.fontMetrics().elidedText(model, Qt.TextElideMode.ElideRight, 145)
        )
        self.mode.setAccessibleName("选择对话模式 · " + model)
        deepseek = "deepseek" in model.lower()
        self.mode.setIcon(
            QIcon(str(HERE / "whale.svg"))
            if deepseek
            else icon("lock-simple" if self.local else "sparkle", MUTED)
        )
        self.model_state(False)
        self.privacy.setText(
            "本地模式仅使用命令，消息不会发送给模型。"
            if self.local
            else "临时对话不归档，不提取或调用个人记忆。消息仍会发给模型。"
            if self.page.temporary
            else "模型按需使用本会话、待办、公文和个人记忆。跨会话查看原话前会询问。"
        )
        self.mode.setToolTip(tip_text(model + " · 切换对话模式\n" + self.privacy.text()))
        memory = self.page.session
        if memory.turn_count or memory.covered:
            covered = memory.covered
            self.count.setText(f"已压缩 {covered} 轮" if covered else "")
        else:
            self.count.clear()
        self.editor.setPlaceholderText(
            "输入 /help 查看本机命令" if self.local
            else "查办事流程、约场地，或者记一件事…" if overview
            else "给校园助手发消息…"
        )
        self.can_send()

    def compose(self, text):
        self.editor.setPlainText(text)
        self.editor.moveCursor(QTextCursor.MoveOperation.End)
        self.editor.setFocus()

    def model_menu(self):
        """仅列出当前后端实际支持的模型和本地命令模式。"""
        if self.worker or self.closing:
            return
        menu = Menu(self.mode)
        menu.setAccessibleName("选择对话模式")
        online = menu.fontMetrics().elidedText(
            self.model or "在线模型不可用", Qt.TextElideMode.ElideRight, 250
        )
        for local, name, symbol in (
            (False, online, "sparkle"),
            (True, "本地模式", "lock-simple"),
        ):
            action = menu.item(
                name.replace("&", "&&"),
                symbol,
                hint="✓" if local == self.local else "",
            )
            if not local and self.model and "deepseek" in self.model.lower():
                action.setIcon(QIcon(str(HERE / "whale.svg")))
            action.setEnabled(local or bool(self.model))
            action.setCheckable(True)
            action.setChecked(local == self.local)
            if local != self.local:
                action.triggered.connect(lambda checked=False, value=local: self.apply_mode(value))
        pos = self.mode.mapToGlobal(self.mode.rect().topLeft())
        pos.setY(pos.y() - menu.sizeHint().height() - 6)
        menu.open_at(pos)

    def command_menu(self):
        menu = Menu(self)
        for name, cmd, symbol in (
            ("查深大办事指南", "/knowledge ", "book-open"),
            ("查询公文通", "/notices ", "bell"),
            ("未完成任务", "/tasks", "check-square"),
            ("查看个人资料", "/profile", "user-circle"),
            ("关于我", "/portrait", "brain"),
            ("长期学习偏好", "/prefs", "sliders-horizontal"),
            ("今天的学习偏好", "/prefs 今天", "calendar-blank"),
            ("全部命令", "/help", "terminal"),
        ):
            if cmd in ("/profile", "/help"):
                menu.addSeparator()
            menu.item(name, symbol, lambda checked=False, s=cmd: self.compose(s), hint=cmd.strip())
        anchor = self.commands if self.commands.isVisible() else self.box
        pos = anchor.mapToGlobal(anchor.rect().topLeft())
        pos.setY(pos.y() - menu.sizeHint().height() - 4)
        menu.exec(pos)
        menu.deleteLater()

    def chat_menu(self):
        menu = Menu(self)
        if self.page.currentIndex() == 1:
            menu.item("目录", "list-bullets", self.jump_menu)
        menu.item("运行记录", "activity", self.trace)
        if self.worker:
            # 回复生成期间仍可查看目录和进度，其他操作等本轮结束。
            menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))
            menu.deleteLater()
            return
        if not self.local:
            menu.item("本地命令", "terminal", self.command_menu)
        menu.addSeparator()
        menu.item("新建独立对话", "plus-circle", self.new_chat, hint=shortcut("N"))
        menu.item("新建临时对话", "clock", lambda: self.new_chat(temporary=True))
        scope = self.page.session.scope
        if not self.page.temporary and scope.independent and self.topics:
            group = menu.group("归入专题")
            for key, name in self.topics.items():
                group.item(
                    name.replace("&", "&&"),
                    "folder",
                    lambda checked=False, k=key: self.assign_topic(k),
                )
        elif scope.topic_id:
            menu.item("新建同专题对话", "chat-circle", lambda: self.new_chat(scope=scope))
        menu.addSeparator()
        menu.item("清空当前对话", "eraser", self.clear_chat)
        menu.item("删除当前对话", "trash", lambda: self.clear_chat(delete=True), danger=True)
        menu.exec(self.more.mapToGlobal(self.more.rect().bottomLeft()))
        menu.deleteLater()

    def clear_chat(self, delete=False):
        if self.worker:
            return
        if self.page.chat_id or self.page.feed.count() > 2 or self.editor.toPlainText().strip():
            prompt = "永久删除这段对话的本机历史和草稿？已保存的资料、学习偏好和经历记录会保留。仅依赖这段聊天的画像和待审建议会撤销。"
            if self.page.chat_id:
                try:
                    affected, linked_tasks = self.history.dependencies(self.page.chat_id)
                except StorageError:
                    QMessageBox.warning(self, "删除失败", "无法核对关联记忆，请稍后再试。")
                    return
                if affected:
                    prompt += f"\n\n{affected} 项记忆将无法再查看这段对话的原话。可在「个人记忆」中单独忘记。"
                if linked_tasks:
                    prompt += f"\n\n{linked_tasks} 项任务会保留确认过的进展，原话链接会断开。"
            choice = QMessageBox.question(
                self,
                "删除对话" if delete else "清空对话",
                prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            if choice != QMessageBox.StandardButton.Yes:
                return
        if self.page.chat_id:
            try:
                self.history.delete(self.page.chat_id)
            except StorageError:
                QMessageBox.warning(self, "删除失败", "未能删除本机历史，请稍后再试。")
                return
        i = self.pages.currentIndex()
        self.chats.blockSignals(True)
        old = self.page
        old.session.clear_short_term()
        self.editor.clear()
        self.pages.removeWidget(old)
        old.deleteLater()
        self.chats.takeItem(i)
        if not delete or not self.pages.count():
            page = ChatPage(
                self._chat_session(old.session.scope, temporary=old.temporary),
                temporary=old.temporary,
            )
            self.pages.insertWidget(i, page)
            self.chats.insertItem(i, self.new_item(old.temporary, old.session.scope))
        i = min(i, self.pages.count() - 1)
        if not self.load_page(i):
            self.chats.blockSignals(False)
            self.new_chat()
            return
        self.pages.setCurrentIndex(i)
        self.chats.setCurrentRow(i)
        self.chats.blockSignals(False)
        self.compose(self.page.draft)
        self.refresh()

    def toggle_memory(self):
        if self.worker:
            return
        if not self.memory_shelf.isHidden():
            self.close_shelves()
            return
        self.memory_shelf.reload(self.page.session)
        self.open_shelf(self.memory_shelf)

    def memory_updated(self):
        self.refresh()
        if self.notices.isVisible():
            self.notices.reload(keep_position=True)

    def show_memory(self):
        if self.worker:
            return
        try:
            panel = MemoryPanel(self, self.page.session)
            panel.exec()
            panel.deleteLater()
            self.memory_updated()
            if not self.memory_shelf.isHidden():
                self.memory_shelf.reload(self.page.session)
        except StorageError:
            QMessageBox.warning(self, "读取失败", "暂时无法打开本机个人记忆。")

    def system_theme_changed(self, *_):
        if self.appearance == "system" and not self.closing:
            apply_theme(self, self.appearance)

    def change_appearance(self, mode, motion):
        self.appearance, self.motion = mode, motion
        options = preferences()
        options.setValue("appearance", mode)
        options.setValue("motion", motion)
        apply_theme(self, mode)

    def preferences(self):
        if self.worker:
            return
        panel = dialogs.Preferences(self)
        if panel.exec() == QDialog.DialogCode.Accepted:
            mode = panel.theme.checkedButton().property("appearance")
            self.change_appearance(mode, panel.motion.isChecked())
            self.recall = panel.recall.isChecked()
            self.extract = panel.extract.isChecked()
            self.apply_mode(panel.local.isChecked())
        elif panel.account_action:
            self.campus_account.run(panel.account_action)
        panel.deleteLater()

    def apply_mode(self, local):
        if self.worker or self.closing or (not local and not self.model):
            return
        self.local = local
        self.service.notices.allow_model(not self.local)
        self.service.mcp.allow(not self.local)
        self.external_shelf.refresh()
        self.briefing.start()
        if self.local or not self.extract:
            self.organizer.learning.cancel()
        self.refresh()

    def trace(self):
        dialog = dialogs.Panel(self, "运行记录", "activity")
        dialog.info("只显示当前对话的处理步骤。关闭应用后清空。")
        log = PlainEdit()
        log.setObjectName("record")
        log.setReadOnly(True)
        log.setMinimumSize(490, 300)
        records = list(self.page.records)
        if self.worker:
            records.append("本轮处理中\n" + "\n".join(self.worker.trace))
            self.worker.trace_added.connect(log.appendPlainText)
        log.setPlainText("\n\n".join(records) or "发送消息后，这里会显示运行记录。")
        log.moveCursor(QTextCursor.MoveOperation.End)
        dialog.body.addWidget(log)
        dialog.buttons()
        dialog.exec()
        dialog.deleteLater()

    def can_send(self):
        self.send.setEnabled(self.worker is None and bool(self.editor.toPlainText().strip()))

    def busy(self, value):
        self.memory_shelf.scroll.setDisabled(value)
        self.memory_shelf.manage.setDisabled(value)
        if not value and not self.memory_shelf.isHidden():
            self.memory_shelf.reload(self.page.session)
        self.task_alerts.banner.setDisabled(value)
        self.briefing.banner.setDisabled(value)
        for view in (
            self.new_btn,
            self.overview_btn,
            self.return_main,
            self.home_btn,
            self.topic_btn,
            self.tasks_btn,
            self.chats,
            self.mode,
            self.memory_btn,
            self.settings_btn,
        ):
            view.setDisabled(value)
        self.share_btn.setEnabled(not value)
        self.model_state(value)
        self.status.setVisible(value)
        self.stop.hide()
        self.skip.hide()
        self.send.show()
        self.can_send()

    def receive(self, delta):
        if self.closing or not self.worker or self.worker.isInterruptionRequested():
            return
        self.page.receive(delta)
        self.status.setVisible(self.page.activity is None)
        self.send.setVisible(not delta)
        self.stop.setVisible(bool(delta))
        self.stop.setEnabled(True)
        self.status.setText("正在生成…" if delta else "正在使用工具…")

    def stop_stream(self):
        if self.worker:
            self.worker.stop()
            self.page.discard_preview()
            self.stop.setEnabled(False)
            self.show_phase("正在停止生成…")

    def show_phase(self, text):
        if self.page.activity is not None:
            self.page.activity.wait_for(text)
            self.status.hide()
        else:
            self.status.setText(text)
            self.status.show()

    def submit(self, *, read_only=False):
        question = self.editor.toPlainText().strip()
        if not question or self.worker or self.closing or self.campus_account.job:
            return
        if question == "/clear":
            self.clear_chat()
            return
        if question == "/exit":
            self.close()
            return
        try:
            job = self.page.session.turn(
                question,
                local=self.local,
                recall=self.recall,
                extract=self.extract,
                read_only=read_only,
            )
        except ValueError as exc:
            self.status.setText(str(exc))
            self.status.show()
            return
        if self.page.currentIndex() == 0 and not self.page.temporary:
            self.chats.currentItem().setText(
                self.chat_title("本地命令" if job.local else "新对话", self.page.session.scope)
            )
        if self.page.currentIndex() == 2:
            self.open_main()
        self.editor.clear()
        self.starters.hide()
        self.fit_chrome()
        self.page.model = None if job.local else self.model
        if self.page.access_card:
            self.page.access_card.hide()
            self.page.access_card.deleteLater()
            self.page.access_card = None
        self.page.add_text(question, sender="我")
        self.status.setText("正在处理…")
        self.worker = TurnWorker(job)
        self.worker.event.connect(self.handle_event)
        self.worker.finished.connect(self.done)
        self.busy(True)
        self.worker.start()

    def handle_event(self, event: Event):
        worker = self.worker
        if (
            not worker
            or self.closing
            or worker.job.id != event.turn_id
            or worker.isInterruptionRequested()
        ):
            return
        match event.kind:
            case Kind.DELTA | Kind.RESET:
                self.receive(event.text)
            case Kind.TOOL_STARTED | Kind.TOOL_PROGRESS:
                self.page.progress(event)
                # 等待外部连接时可以停止，已提交的操作无法用停止生成撤回。
                self.stop.setVisible(event.can_stop)
                self.stop.setEnabled(event.can_stop)
                self.send.setVisible(not event.can_stop)
                self.status.setText("正在使用工具…")
                self.status.setVisible(self.page.activity is None)
            case Kind.TOOL_FINISHED:
                self.page.steps.append(event)
                self.page.progress()
            case Kind.PAYMENT:
                self.open_payment(event.payment_ref)
            case Kind.REVIEW | Kind.THINKING:
                if event.kind == Kind.THINKING:
                    phase = "正在整理回答…" if self.page.steps else "正在思考…"
                elif event.status:
                    phase = (
                        "正在整理核验结果…"
                        if event.status in {"fallback", "evidence"}
                        else "正在重新核对…"
                    )
                else:
                    phase = "正在核对回答依据…"
                self.show_phase(phase)
                self.stop.setVisible(event.can_stop)
                self.stop.setEnabled(event.can_stop)
                self.send.setVisible(not event.can_stop)
            case Kind.CONFIRM:
                if event.booking is not None:
                    self.review_booking(event.booking, event.request_id)
                elif event.review is not None:
                    self.review_tasks(event.review, event.request_id)
                else:
                    self.approve(event)

    def review_booking(self, review, request_id):
        worker = self.worker
        if not worker or self.closing or worker.isInterruptionRequested():
            return
        self.focus_chat()
        self.page.discard_preview()
        text = "请核对要取消的预约。" if review.cancel else "请核对场地、时段和费用。"
        card = BookingCard(review)
        self.show_review(text, card)

        def decided(choice):
            if worker is self.worker:
                self.page.discard_preview()
                self.status.setText("正在核对校方订单…" if choice else "未提交")
                self.status.show()
                worker.job.respond(request_id, choice)

        card.decided.connect(decided)

    def review_tasks(self, review, request_id):
        worker = self.worker
        if not worker or self.closing or worker.isInterruptionRequested():
            return
        self.focus_chat()
        self.page.discard_preview()
        count = len(review.drafts)
        target = f"「{review.topic}」专题的" if review.topic else ""
        text = f"已识别出 {count} 条待办事项，确认时间和内容后即可加入{target}待办列表。"
        if review.paused:
            text = f"已重新打开这 {count} 条待办，确认勾选的项目后即可加入{target}待办列表。"
        card = TaskCard(review)
        self.show_review(text, card)

        def decided(selection):
            if worker is self.worker:
                self.page.discard_preview()
                self.status.setText(
                    "暂未添加" if isinstance(selection, PausedTasks) else "正在保存…"
                )
                self.status.show()
                worker.job.respond(request_id, selection)

        card.decided.connect(decided)

    def show_review(self, text, card):
        self.page.clear_progress()
        row = ReplyRow(text, "校园助手", model=self.page.model, question=self.page.last_question)
        row.toolbar.hide()
        shadow(card, 12, 3, 12)
        row.content.addWidget(card)
        self.page.live = row
        self.page.feed.insertWidget(self.page.feed.count() - 1, row)
        self.page.bottom()
        self.stop.hide()
        self.send.show()
        self.model_state(False)
        self.status.hide()

    def approve(self, event):
        if not self.closing and self.worker and not self.worker.isInterruptionRequested():
            worker = self.worker
            approved = False
            try:
                approved = dialogs.confirm(self, event.text, event.action, local=worker.job.local)
            finally:
                worker.job.respond(event.request_id, approved)

    def done(self):
        task = self.worker
        if self.closing:
            self.worker = None
            task.deleteLater()
            self.close()
            return
        self.page.clear_progress()
        if task.result.failed or task.result.local:
            self.page.discard_preview()
        for notice in task.notices:
            self.page.add_text(notice, sender="本机")
        if task.result.status == RunStatus.UNVERIFIED and not task.result.receipts:
            # 正文已注明没有核验。这是一份回答，不是程序报错，链接也要能点开。
            self.page.add_text(task.result, sender="校园助手")
            self.complete_turn()
            return
        if task.result.failed or task.result.local:
            self.page.add_text(task.result, sender="本机", error=task.result.failed)
            self.complete_turn()
            return
        # 生成与归档已经结束。剩余的是界面显示，不能再将其当作可取消的请求。
        self.send.hide()
        self.stop.hide()
        self.skip.show()
        self.status.setText("正在显示回复…")
        self.model_state(False)
        self.page.finish_answer(task.result, self.complete_turn)

    def complete_turn(self):
        task = self.worker
        self.worker = None
        task.deleteLater()
        if task.result.saved is not None:
            self.page.chat_id = task.result.saved.id
            if self.page.latest is not None:
                self.page.latest.setObjectName(f"answer-{task.job.id}")
                self.organizer.deliver()
            self.chats.currentItem().setData(Qt.ItemDataRole.UserRole, task.result.saved.id)
            self.chats.currentItem().setText(
                self.chat_title(task.result.saved.title, task.result.saved.scope)
            )
            self.chats.currentItem().setToolTip(tip_text(self.chats.currentItem().text()))
        if task.result.save_failed:
            self.page.add_text(
                "这轮问答未能写入本机历史，关闭应用前请复制需要保留的内容。",
                sender="本机",
                error=True,
            )
        step = len(self.page.records) + 1
        self.page.records.append(f"第 {step} 条消息\n" + "\n".join(task.trace))
        if task.result.access:
            self.page.access_card = AccessCard(self, task.result)
            self.page.feed.insertWidget(self.page.feed.count() - 1, self.page.access_card)
        self.busy(False)
        self.refresh_identity()
        self.refresh()
        self.task_alerts.refresh()
        if self.notices.isVisible():
            self.notices.reload(keep_position=True)
        else:
            try:
                self.update_unread(self.service.notices.unread_count())
            except StorageError:
                self.notice_badge.hide()
        self.editor.setFocus()

    def closeEvent(self, event):
        self.closing = True
        self.task_alerts.close()
        self.briefing.close()
        self.notices.inbox.allow_model(False)
        self.campus_account.shutdown()
        self.booking_timer.stop()
        if self.payment_window:
            self.payment_window.reject()
        self.notices.stop_schedule()
        self.sports.leave()
        self.shuttle.shutdown()
        if self.tray:
            self.tray.hide()
        if self.notices.active:
            self.notices.stop(clear_session=False)
        if self.worker:
            self.page.show_all()
        if self.worker is not None:
            self.worker.stop()
            self.page.discard_preview()
            self.page.clear_progress()
            self.stop.setEnabled(False)
            self.status.setText("正在停止请求并关闭窗口…")
            self.status.show()
            event.ignore()
        elif self.notices.active:
            self.status.setText("正在结束公文通会话…")
            self.status.show()
            event.ignore()
        else:
            self.organizer.close()
            event.accept()
