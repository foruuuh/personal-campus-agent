"""本地查看、授权和运行状态窗口。界面文字均按纯文本展示。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import Menu, PlainEdit
from app.desktop.theme import ACCENT, MUTED, THEMES, glyph, icon, label
from app.services import CampusSystem, StorageError


def button(row, title, callback):
    item = QPushButton(title)
    item.setAutoDefault(False)
    item.clicked.connect(callback)
    row.addWidget(item)
    return item


def choices(items, value=None):
    box = QComboBox()
    for key, text in items.items():
        box.addItem(text, key)
    if value is not None:
        box.setCurrentIndex(box.findData(value))
    return box


class FieldForm(QFormLayout):
    """让 Qt 保留标签与输入控件的关联，字段名和字段值分层显示。"""

    def __init__(self):
        super().__init__()
        self.setHorizontalSpacing(16)
        self.setVerticalSpacing(11)
        self.setLabelAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)

    def add_field(self, title, field):
        self.addRow(title, field)
        self.labelForField(field).setObjectName("fieldLabel")


class RecordTable(QTableWidget):
    """本地记录共用表头和空状态。空状态不占据数据行。"""

    def __init__(self, titles, *, stretch, symbol, empty):
        super().__init__(0, len(titles))
        self.setObjectName("memories")
        self.setHorizontalHeaderLabels(titles)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(40)
        self.setShowGrid(False)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(stretch, QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.empty = QWidget()
        self.empty.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        placeholder = QVBoxLayout(self.empty)
        placeholder.setSpacing(9)
        placeholder.setContentsMargins(0, 2, 0, 2)
        placeholder.addStretch()
        placeholder.addWidget(glyph(symbol, MUTED, 29), 0, Qt.AlignmentFlag.AlignHCenter)
        self.placeholder = label(empty, 14, MUTED)
        placeholder.addWidget(self.placeholder, 0, Qt.AlignmentFlag.AlignHCenter)
        placeholder.addStretch()
        layout = QVBoxLayout(self.viewport())
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.empty)

    def setRowCount(self, count):
        super().setRowCount(count)
        self.empty.setVisible(count == 0)


class SettingSwitch(QCheckBox):
    """整行只有一个开关，同一控件支持鼠标、键盘和读屏。"""

    def __init__(self, title, hint, enabled):
        super().__init__(objectName="settingRow")
        self.setAccessibleName(title)
        self.setAccessibleDescription(hint)
        self.setChecked(enabled)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setLayoutDirection(Qt.LayoutDirection.RightToLeft)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        column = QVBoxLayout(self)
        # 使用独立的从左到右的文本区，右侧留给原生开关。
        column.setContentsMargins(10, 7, 60, 7)
        column.setSpacing(2)
        for text, role, size in ((title, "settingName", 14), (hint, "settingHint", 12)):
            if not text:
                continue
            line = label(text, size, role=role)
            line.setLayoutDirection(Qt.LayoutDirection.LeftToRight)
            line.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            line.setWordWrap(True)
            line.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            column.addWidget(line)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def sizeHint(self):
        return self.layout().sizeHint().expandedTo(super().sizeHint())

    def minimumSizeHint(self):
        return self.layout().minimumSize()


class Panel(QDialog):
    def __init__(self, parent, title, symbol):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(412)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(24, 22, 24, 22)
        self.body.setSpacing(13)
        heading = QHBoxLayout()
        self.top = heading
        heading.setSpacing(9)
        badge = glyph(symbol, ACCENT, 22)
        badge.setFixedSize(24, 34)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setObjectName("softMark")
        heading.addWidget(badge)
        heading.addWidget(label(title, role="pageTitle"))
        heading.addStretch()
        self.body.addLayout(heading)

    def showEvent(self, event):
        super().showEvent(event)
        # 固定的最小宽度会盖过布局算出的尺寸，较宽的内容和折行文字需要补足。
        need = self.body.minimumSize()
        width = max(self.width(), min(need.width(), self.maximumWidth()))
        height = max(need.height(), self.body.minimumHeightForWidth(width))
        self.resize(width, max(self.height(), height))

    def info(self, text):
        caption = label(text, 13, MUTED)
        caption.setWordWrap(True)
        self.body.addWidget(caption)

    def setting(self, title, hint, enabled, *, group=None):
        layout = group if group is not None else self.body
        if group is None:
            layout.addWidget(QFrame(objectName="line"))
        toggle = SettingSwitch(title, hint, enabled)
        layout.addWidget(toggle)
        return toggle

    def buttons(self, action=None, danger=False):
        row = QHBoxLayout()
        row.addStretch()
        if action:
            cancel = QPushButton("取消")
            cancel.setDefault(True)
            cancel.clicked.connect(self.reject)
            row.addWidget(cancel)
        ok = QPushButton(action or "完成")
        ok.setAutoDefault(not action)
        ok.setObjectName("danger" if danger else "primary")
        ok.clicked.connect(self.accept)
        row.addWidget(ok)
        self.body.addLayout(row)


def confirm(parent, prompt, operation, *, local=False):
    """确认用途来自事件，提示语和用户输入不参与判断。"""
    sharing = operation in {
        "memory.read",
        "portrait.read",
        "tasks.read",
        "tasks.source",
        "notices.list",
        "notices.preview",
        "notices.detail",
    }
    task = operation.startswith(("tasks.", "notices."))
    deleting = operation in {"local.clear", "tasks.delete"}
    shuttle = operation.startswith("shuttle.")
    action = {
        "tasks.delete": "确认删除",
        "local.clear": "确认清除",
        "shuttle.cancel": "取消提醒",
        "shuttle.write": "设置提醒",
        "notices.mark": "确认修改",
    }.get(operation, "确认共享" if sharing else "确认保存")
    dialog = Panel(parent, "请核对本次操作", "shield-check")
    preview = PlainEdit(prompt)
    preview.setObjectName("record")
    preview.setReadOnly(True)
    preview.setMinimumWidth(380)
    preview.setFixedHeight(260 if task else 135)
    dialog.body.addWidget(preview)
    dialog.info(
        "提醒仅在应用运行且电脑唤醒时有效。可在侧栏「荔园小巴」查看或取消。"
        if shuttle
        else "仅本轮读取这条跨会话原话。相关回答保存在本机，不会自动用于后续对话。"
        if operation == "tasks.source"
        else "操作结果会保存在当前会话。涉及多项时，请一次核对整份清单。"
        if task and not sharing
        else "本轮会把这些资料发给模型。回复中提到的内容可能随本会话上下文或摘要再次发送。"
        if sharing
        else "此次修改会影响本机保存的长期记忆或当日设置。"
    )
    if not shuttle and not task and not parent.page.temporary and not local:
        dialog.info("这项授权与聊天历史分开管理。本轮完整问答仍会保存在本机。")
    dialog.buttons(action, deleting)
    approved = dialog.exec() == QDialog.DialogCode.Accepted
    dialog.deleteLater()
    return approved


_SERVICE_TITLES = {
    CampusSystem.NOTICES: ("公文通", "bell"),
    CampusSystem.SPORTS: ("体育场馆", "basketball"),
}
_CONNECTION_TEXT = {
    "guest": "未连接",
    "saved": "待连接",
    "restoring": "正在恢复",
    "signing_in": "正在登录",
    "verifying": "等待验证",
    "connected": "已连接",
    "expired": "已过期",
    "offline": "连接失败",
    "signing_out": "正在退出",
}


def fill_account_menu(menu, auth, choose):
    """账号菜单只读本机状态，展开菜单不会触发连接。"""
    menu.clear()
    menu.setMinimumWidth(258)
    try:
        state = auth.account_status()
        services = {system: auth.status(system) for system in _SERVICE_TITLES}
    except StorageError:
        menu.addAction("无法读取账号状态").setEnabled(False)
        return
    identity = state.label or "游客"
    hint = _CONNECTION_TEXT[state.state.value] if state.label else ""
    if state.connected:
        hint = "保持登录" if state.persistent else "仅本次"
    menu.item(identity, "user-circle", hint=hint).setEnabled(False)
    menu.addSeparator()
    for system, status in services.items():
        title, symbol = _SERVICE_TITLES[system]
        text = _CONNECTION_TEXT[status.state.value]
        connect = not (state.busy or status.connected) and bool(
            state.connected or state.label or status.recoverable
        )
        if status.waiting_for_sso:
            text = "等待恢复校园会话"
        elif connect and not status.recoverable:
            text += " · 登录"
        elif connect and status.state.value == "offline":
            text += " · 重试连接"
        entry = menu.item(title, symbol, hint=text)
        entry.setEnabled(connect and not status.waiting_for_sso)
        entry.triggered.connect(lambda _checked=False, target=system: choose(target))
    menu.addSeparator()
    if state.busy:
        menu.addAction("校园服务处理中…").setEnabled(False)
        return

    def item(title, action):
        symbols = {
            "login": "sign-in",
            "restore": "arrow-clockwise",
            "switch": "arrows-clockwise",
            "logout": "sign-out",
            "forget": "user-minus",
        }
        entry = menu.item(title, symbols[action], danger=action == "forget")
        entry.setData(action)
        entry.triggered.connect(lambda: choose(action))

    pending = [s for s in services.values() if not s.connected and not s.waiting_for_sso]
    if not state.connected:
        if any(s.recoverable for s in pending):
            item("恢复会话", "restore")
        else:
            item("登录校园账号…", "login")
    if any(s.state.value == "offline" and s.recoverable for s in pending):
        item("重新登录…", "login")
    if state.connected or state.label or state.remembered:
        item("切换账号…", "switch")
        menu.addSeparator()
        if state.connected or state.label:
            item("退出登录", "logout")
        item("退出并忘记账号…", "forget")


class ScheduleRow(QPushButton):
    """二级面板只编辑草稿，点「应用设置」后才写入。"""

    def __init__(self, title, service, editor, describe):
        super().__init__(objectName="scheduleRow")
        self.setAutoDefault(False)
        self.setAccessibleName(title)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.service = service
        self.editor = editor
        self.describe = describe
        self.summary = label("", 13, MUTED)
        row = QHBoxLayout(self)
        row.setContentsMargins(11, 0, 10, 0)
        row.setSpacing(6)
        for child in (label(title, role="settingName"), self.summary, glyph("caret-right", MUTED, 14)):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            row.addWidget(child)
        row.setStretch(0, 1)
        self.clicked.connect(self.edit)
        self.load()

    def load(self):
        try:
            self.saved = self.service.options()
        except StorageError:
            self.saved = None
        self.preview(self.saved)

    def preview(self, options):
        self.draft = options
        if options is None:
            text = "读取失败，点击重试"
        else:
            text = self.describe(options) if options.enabled else "已关闭"
        self.summary.setText(text)
        self.setAccessibleDescription(text)

    def edit(self):
        if self.draft is None:
            self.load()
            if self.draft is None:
                return
        dialog = self.editor(self.draft)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            self.preview(dialog.values())
        dialog.deleteLater()


class Preferences(Panel):
    def __init__(self, parent):
        from app.desktop.briefing_panel import BriefingSettings
        from app.desktop.reminders import ReminderSettings, lead_label

        super().__init__(parent, "偏好设置", "sliders-horizontal")
        self.setMinimumWidth(468)
        self.body.setSpacing(11)
        self.account_action = None
        self.account = QPushButton("校园账号")
        self.account.setAutoDefault(False)
        self.account_menu = Menu(self.account)
        self.account_menu.aboutToShow.connect(self.refresh_account)
        self.account.setMenu(self.account_menu)
        self.top.addWidget(self.account)
        interface = self.section()
        appearance = QHBoxLayout()
        appearance.setContentsMargins(11, 6, 10, 4)
        appearance.addWidget(label("外观主题", role="settingName"))
        appearance.addStretch()
        tabs = QFrame(objectName="appearanceOptions")
        options = QHBoxLayout(tabs)
        options.setContentsMargins(3, 3, 3, 3)
        options.setSpacing(2)
        self.theme = QButtonGroup(self)
        symbols = {"light": "sun", "dark": "moon", "system": "desktop"}
        for key, title in THEMES.items():
            item = QPushButton(icon(symbols[key]), title, objectName="appearanceOption")
            item.setAutoDefault(False)
            item.setCursor(Qt.CursorShape.PointingHandCursor)
            item.setCheckable(True)
            item.setProperty("appearance", key)
            item.setChecked(key == parent.appearance)
            self.theme.addButton(item)
            options.addWidget(item)
        appearance.addWidget(tabs)
        interface.addLayout(appearance)
        self.motion = self.setting("界面动效", "", parent.motion, group=interface)
        schedule = self.section("通知与提醒")
        self.daily = ScheduleRow(
            "每日简报",
            parent.service.briefing,
            lambda options: BriefingSettings(
                self, options, self.local.isChecked(), action="确定"
            ),
            lambda options: f"{options.hour:02d}:{options.minute:02d}",
        )
        self.reminders = ScheduleRow(
            "待办提醒",
            parent.service.reminders,
            lambda options: ReminderSettings(self, options, action="确定"),
            lambda options: lead_label(options.lead_minutes),
        )
        schedule.addWidget(self.daily)
        schedule.addWidget(self.reminders)
        behavior = self.section("对话与记忆")
        local_hint = (
            "仅使用本机命令，不向模型发送消息"
            if parent.model
            else "未配置模型，请填写 .env 后重启应用"
        )
        self.local = self.setting("本地模式", local_hint, parent.local, group=behavior)
        self.local.setEnabled(bool(parent.model))
        self.recall = self.setting(
            "自动引用记忆",
            "带入核心记忆和相关摘要，关闭后仍可按需查询",
            parent.recall, group=behavior,
        )
        self.extract = self.setting(
            "回复后提炼记忆",
            "模型分析本轮问答、最近两轮摘录和已授权摘要",
            parent.extract, group=behavior,
        )
        for box in (self.recall, self.extract):
            box.setDisabled(parent.local)
            self.local.toggled.connect(box.setDisabled)
        self.buttons("应用设置")
        # 开关由两个标签叠放，不能压缩到单行控件的最小高度。
        self.setMinimumHeight(self.sizeHint().height())

    def section(self, title=None):
        section = QVBoxLayout()
        section.setSpacing(6)
        if title:
            section.addWidget(label(title, role="fieldLabel"))
        group = QFrame(objectName="settingGroup")
        layout = QVBoxLayout(group)
        layout.setContentsMargins(5, 4, 5, 4)
        layout.setSpacing(0)
        section.addWidget(group)
        self.body.addLayout(section)
        return layout

    def accept(self):
        window = self.parent()
        schedules = ((self.reminders, window.task_alerts), (self.daily, window.briefing))
        changes = [(row, ctl) for row, ctl in schedules if row.draft != row.saved]
        saved = ""
        try:
            for row, controller in changes:
                if not controller.current() or row.service is not controller.service:
                    QMessageBox.warning(self, "账号已变化", "请重新打开偏好设置。")
                    return
                if row.saved != row.service.options():
                    row.load()
                    QMessageBox.warning(self, "设置已更新", f"请重新核对{row.accessibleName()}。")
                    return
            for row, controller in changes:
                row.saved = row.service.configure(row.draft)
                saved = f"{row.accessibleName()}已保存。"
                if row is self.reminders:
                    controller.refresh()
        except StorageError:
            QMessageBox.warning(self, "未能保存", f"{saved}{row.accessibleName()}暂时无法保存，请重试。")
            return
        super().accept()

    def refresh_account(self):
        fill_account_menu(self.account_menu, self.parent().service.auth, self.choose_account)

    def choose_account(self, action):
        self.account_action = action
        self.reject()
