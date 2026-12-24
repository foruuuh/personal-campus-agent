"""公文通侧栏。界面只读本地列表，认证、联网和钥匙串操作在后台串行执行。"""

from datetime import date, datetime
from html import escape

from PySide6.QtCore import QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)
from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu import BoardError, InboxItem, NoticeDetail, NoticeInbox, SyncResult
from app.campus.szu.inbox import INTERVALS, InboxOptions
from app.campus.szu.recommend import new_alerts, recommendations
from app.campus.szu.schemas import CATEGORIES, DetailFetch
from app.desktop.dialogs import Panel
from app.desktop.notice_account import LoginDialog, VerificationDialog
from app.desktop.notice_worker import NoticeRequest, NoticeWorker
from app.desktop.theme import ACCENT, COLORS as THEME, DANGER, INK, MUTED, glyph, icon, label
from app.desktop.widgets import button

PAGE_SIZE = 15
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
    badge.setStyleSheet(f"color:{fg};background:{bg};border-radius:7px;padding:3px 6px;")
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
            detail.setToolTip(escape(extra))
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

    def __init__(self, sessions):
        super().__init__()
        self.setObjectName("noticePanel")
        self.inbox = NoticeInbox(sessions)
        self.worker = None
        self.busy = False
        self.stopping = False
        self.ready = False
        self.paused = False
        self.warning = ""
        self.verification = None
        self.matches = {}
        self.waiter = None
        self.detail_waiter = None
        self.timer = QTimer(self, singleShot=True)
        self.timer.timeout.connect(self.scheduled_sync)
        try:
            self.prefs = self.inbox.options()
        except SQLAlchemyError:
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
            "user-circle", "", "账号与登录", self.account, color=MUTED, size=18
        )
        if self.prefs.login_ref:
            self.account_btn.setToolTip("已记住登录信息 · 更新账号与密码")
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
        self.restore_timer = QTimer(self, singleShot=True)
        self.restore_timer.timeout.connect(self.restore_schedule)
        if self.prefs.interval and self.prefs.login_ref:
            self.restore_timer.start(500)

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
        self.search = QLineEdit()
        self.search.setObjectName("noticeSearch")
        self.search.setPlaceholderText("搜索标题、时间或地点")
        self.search.setAccessibleName("搜索本地公文")
        self.search.addAction(icon("magnifying-glass"), QLineEdit.ActionPosition.LeadingPosition)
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
        self.article = QTextBrowser()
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
        self.message.setStyleSheet(f"color:{DANGER if error else ACCENT};")
        self.message.setText(message)
        self.message.setVisible(bool(message))

    def reload(self, *, keep_position=False):
        self.debounce.stop()
        try:
            self.matches = recommendations(self.inbox) if self.tabs.checkedId() == 3 else {}
            filters = self.filters()
            total = self.inbox.count(**filters)
            unread = self.inbox.count(**(filters | {"unread_only": True}))
            self.unread_changed.emit(self.inbox.unread_count())
            self.offset = min(self.offset, max(0, (total - 1) // PAGE_SIZE * PAGE_SIZE))
            items = self.inbox.list_notices(**filters, offset=self.offset, limit=PAGE_SIZE)
            empty = not items and self.inbox.count() == 0
        except SQLAlchemyError:
            self.notify("暂时无法读取本地收件箱，请稍后重试。", error=True)
            return
        self.summary.setText(self.last_sync or "本地收件箱")
        self.sync_btn.setVisible(not empty)
        self.mark_all.setEnabled(unread > 0)
        self.tally.setText(f"{unread} 条未读")
        self.scroll.setVisible(bool(items))
        self.blank.setVisible(not items)
        self.login.setVisible(empty)
        if empty:
            self.blank_title.setText("同步深大公文通")
            self.blank_help.setText("使用深大统一身份认证登录，\n在后台同步六个栏目的通知。")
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
        except SQLAlchemyError:
            self.notify("批量标记失败，请稍后重试。", error=True)

    def mark(self, key, read):
        try:
            self.inbox.mark_read(key, read=read)
            if self.current:
                self.set_read(read)
                self.unread_changed.emit(self.inbox.unread_count())
            else:
                self.reload(keep_position=True)
        except (BoardError, SQLAlchemyError):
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
        except (BoardError, SQLAlchemyError, ValueError):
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
        except SQLAlchemyError:
            self.notify("未读数暂时无法更新。", error=True)

    def sync(self):
        self.request()

    def ask_login(self):
        return LoginDialog(self, remembered=bool(self.prefs.login_ref)).ask()

    def account(self):
        if self.busy:
            return
        self.timer.stop()
        self.restore_timer.stop()
        credentials = self.ask_login()
        if credentials:
            self.request(credentials=credentials)
        else:
            self.update_schedule()
            if self.prefs.interval and self.prefs.login_ref and not self.ready:
                self.restore_timer.start(500)

    def account_changed(self, saved, warning):
        self.warning = warning
        try:
            self.prefs = self.inbox.options()
        except SQLAlchemyError:
            self.warning = "暂时无法读取登录设置，请重新打开收件箱。"
        self.account_btn.setToolTip("已记住登录信息 · 更新账号与密码" if saved else "账号与登录")

    def forget(self):
        if (
            QMessageBox.question(
                self,
                "退出深大公文通",
                "结束后台会话并从钥匙串删除登录信息？本地公文和已读状态将保留。",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel,
            )
            == QMessageBox.StandardButton.Yes
        ):
            self.request(forget=True)

    def signed_out(self):
        self.ready = False
        self.paused = True
        self.account_changed(False, "")
        self.update_schedule()
        self.set_busy(False)
        self.notify("已退出并清除登录信息，本地公文已保留。")

    def verify(self, image, reply):
        if self.stopping or self.background or not self.isVisible():
            reply.put(None)
            return
        dialog = VerificationDialog(self, image)
        self.verification = dialog

        def done(result):
            reply.put(dialog.code.text().strip() if result == QDialog.DialogCode.Accepted else None)
            self.verification = None
            dialog.deleteLater()

        dialog.finished.connect(done)
        dialog.open()

    def restore_schedule(self):
        if self.prefs.interval and self.prefs.login_ref and not self.ready and not self.paused:
            self.request(reuse_only=True)

    def settings(self):
        panel = Panel(self, "同步与提醒", "bell")
        panel.setMinimumWidth(468)
        period = QComboBox()
        period.setAccessibleName("定时同步")
        for minutes in INTERVALS:
            period.addItem(f"每 {minutes} 分钟" if minutes else "手动同步", minutes)
        period.setCurrentIndex(INTERVALS.index(self.prefs.interval))
        row = QHBoxLayout()
        row.addWidget(label("定时同步", 14, bold=True))
        row.addStretch()
        row.addWidget(period)
        panel.body.addLayout(row)
        panel.info(
            "收起面板后仍会在后台同步。记住账号和密码后，重新打开应用会自动恢复定时同步。学校要求额外验证时暂停。"
        )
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
                if (
                    self.prefs.interval
                    and not self.ready
                    and self.prefs.login_ref
                    and not self.paused
                ):
                    self.restore_schedule()
                elif self.prefs.interval and not self.ready:
                    self.notify("请登录并同步一次，即可开始定时同步。")
                else:
                    self.notify()
            except SQLAlchemyError:
                self.notify("保存同步设置失败，请重试。", error=True)
        panel.deleteLater()

    def update_schedule(self):
        self.timer.stop()
        interval = self.prefs.interval
        text = "同步与提醒"
        if interval:
            if self.ready:
                self.timer.start(interval * 60_000)
                text = f"每 {interval} 分钟同步"
            else:
                text = "定时同步已暂停"
        self.settings_btn.setText("  " + text)
        hint = "收起公文通"
        if self.ready:
            hint += "，继续定时同步" if interval else "，保留本次登录供聊天使用"
        self.close_button.setToolTip(hint)

    def scheduled_sync(self):
        if not self.prefs.interval or not self.ready or not self.worker:
            return
        if self.busy:
            self.timer.start(15_000)
            return
        self.request(reuse_only=True)

    def agent_refresh(self, waiter):
        """只使用已有会话或本人主动保存的登录信息。"""
        if self.stopping or (not self.ready and (not self.prefs.login_ref or self.paused)):
            waiter.put("当前没有有效登录，请在公文通中手动同步。以下为本地结果。")
        elif self.waiter is not None or (self.busy and self.requested_item):
            waiter.put("公文通正在处理其他请求，以下为本地结果。")
        else:
            self.waiter = waiter
            if not self.busy:
                self.request(reuse_only=True)

    def agent_detail(self, key, waiter):
        """后台只缓存本人收件箱中的公文，不打开阅读视图或互动式登录。"""
        if self.busy or self.stopping:
            waiter.put(DetailFetch.BUSY)
            return
        if not self.ready and (not self.prefs.login_ref or self.paused):
            waiter.put(DetailFetch.LOGIN_REQUIRED)
            return
        try:
            items = self.inbox.list_notices(notice_ids=(key,), limit=1)
        except SQLAlchemyError:
            items = []
        if not items:
            waiter.put(DetailFetch.UNAVAILABLE)
            return
        self.detail_waiter = waiter
        self.request(items[0], reuse_only=True, peek=True)

    def resolve_detail(self, status=DetailFetch.UNAVAILABLE):
        if self.detail_waiter is not None:
            self.detail_waiter.put(status)
            self.detail_waiter = None

    def resolve_refresh(self, message):
        if self.waiter is not None:
            self.waiter.put(message)
            self.waiter = None

    def refresh_detail(self):
        self.request(self.current, refresh=True)

    def menu(self):
        menu = QMenu(self)
        menu.addAction("账号与登录…", self.account)
        if self.prefs.login_ref:
            menu.addAction("退出并忘记账号密码…", self.forget)
        menu.addSeparator()
        menu.addAction("同步与提醒…", self.settings)
        if not self.current:
            menu.addAction("重新检查首页和所有栏目", lambda: self.request(refresh=True))
        else:
            menu.addAction("刷新正文", self.refresh_detail)
        if self.ready:
            menu.addAction("结束后台会话", self.stop)
        menu.exec(self.options.mapToGlobal(self.options.rect().bottomRight()))
        menu.deleteLater()

    def request(
        self,
        item=None,
        *,
        refresh=False,
        reuse_only=False,
        credentials=None,
        forget=False,
        peek=False,
    ):
        if self.busy or self.stopping:
            return
        self.restore_timer.stop()
        if not (self.ready or credentials or forget or reuse_only) and (
            not self.prefs.login_ref or self.paused
        ):
            credentials = self.ask_login()
            if not credentials:
                return
        if forget or credentials:
            self.ready = False
            self.paused = True
        self.warning = ""
        self.background = reuse_only
        if not item:
            self.timer.stop()
        if not self.worker:
            self.worker = NoticeWorker(self.inbox)
            self.worker.progress.connect(self.progress)
            self.worker.failed.connect(self.failed)
            self.worker.retryable.connect(self.retry_later)
            self.worker.completed.connect(self.completed)
            self.worker.verify.connect(self.verify)
            self.worker.account_changed.connect(self.account_changed)
            self.worker.signed_out.connect(self.signed_out)
            self.worker.finished.connect(self.finished)
            self.worker.start()
        self.requested_item = item
        self.set_busy(True)
        self.notify("正在清除登录信息…" if forget else "正在连接深大公文通…")
        self.worker.requests.put(
            NoticeRequest(
                item.notice_id if item else None,
                refresh,
                reuse_only,
                credentials,
                forget,
                peek=peek,
            )
        )

    def set_busy(self, busy):
        self.busy = busy
        self.options.setDisabled(busy)
        self.account_btn.setDisabled(busy)
        self.views.setDisabled(busy)

    def progress(self, message):
        if not self.stopping:
            self.notify(message)

    def retry_later(self, message):
        self.resolve_detail()
        if self.stopping:
            return
        self.set_busy(False)
        self.ready = True
        self.paused = False
        self.update_schedule()
        self.resolve_refresh("暂时未能同步，以下为本地结果。")
        if self.timer.isActive() and not self.requested_item:
            message += "将在下个同步周期重试。"
        self.notify(message, error=True)

    def failed(self, message, status):
        self.resolve_detail(status)
        if self.verification:
            self.verification.reject()
        self.ready = False
        self.paused = True
        self.update_schedule()
        self.resolve_refresh("同步失败，以下为已有的本地结果。")
        if not self.stopping:
            self.set_busy(False)
            self.notify(message, error=True)

    def completed(self, result):
        if self.stopping:
            return
        self.ready = True
        self.paused = False
        if isinstance(result, SyncResult) or not self.timer.isActive():
            self.update_schedule()
        self.set_busy(False)
        self.notify()
        if isinstance(result, SyncResult):
            self.resolve_refresh(
                "部分栏目同步失败，结果可能不完整。" if result.failures else "已同步公文通。"
            )
            self.last_sync = f"{datetime.now():%H:%M} 同步 · 新增 {result.added} 条"
            if result.failures:
                self.notify("、".join(result.failures) + "同步不完整，下次将重试。", error=True)
            if self.background:
                self.reload(keep_position=True)
            else:
                self.reset_page()
            try:
                hits = new_alerts(self.inbox, result)
                if hits:
                    self.alerts.emit(len(hits), self.prefs.desktop_alerts)
            except SQLAlchemyError:
                self.notify("公文已同步，暂时无法筛选推荐。", error=True)
        elif self.detail_waiter is not None:
            self.resolve_detail(DetailFetch.READY)
        else:
            self.show_detail(self.requested_item, result)
        if self.warning:
            self.notify(self.warning, error=True)

    def stop(self):
        self.resolve_detail()
        self.restore_timer.stop()
        if self.verification:
            self.verification.reject()
        if self.ready:
            self.paused = True
        self.ready = False
        self.update_schedule()
        self.resolve_refresh("已停止同步，以下为本地结果。")
        if self.worker and not self.stopping:
            self.stopping = True
            self.set_busy(True)
            self.notify("正在结束后台会话…")
            self.worker.stop()

    def finished(self):
        self.resolve_detail()
        self.worker.deleteLater()
        self.worker = None
        self.stopping = False
        self.set_busy(False)
        self.notify()
        self.reload(keep_position=True)
        self.stopped.emit()
