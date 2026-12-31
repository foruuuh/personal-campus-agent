"""本地查看、授权和运行状态窗口。界面文字均按纯文本展示。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import Menu, PlainEdit
from app.desktop.theme import ACCENT, MUTED, THEMES, glyph, label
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
        placeholder.addWidget(glyph(symbol, ACCENT, 29), 0, Qt.AlignmentFlag.AlignHCenter)
        placeholder.addWidget(label(empty, 14, MUTED), 0, Qt.AlignmentFlag.AlignHCenter)
        placeholder.addStretch()
        layout = QVBoxLayout(self.viewport())
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.empty)

    def setRowCount(self, count):
        super().setRowCount(count)
        self.empty.setVisible(count == 0)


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
        heading.setSpacing(10)
        badge = glyph(symbol, ACCENT, 22)
        badge.setFixedSize(40, 40)
        badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        badge.setObjectName("softMark")
        heading.addWidget(badge)
        heading.addWidget(label(title, 19, bold=True))
        heading.addStretch()
        self.body.addLayout(heading)

    def info(self, text):
        caption = label(text, 13, MUTED)
        caption.setWordWrap(True)
        self.body.addWidget(caption)

    def setting(self, title, hint, enabled):
        self.body.addWidget(QFrame(objectName="line"))
        row = QHBoxLayout()
        row.setSpacing(20)
        text = QVBoxLayout()
        text.setSpacing(4)
        text.addWidget(label(title, 14, bold=True))
        detail = label(hint, 13, MUTED)
        detail.setWordWrap(True)
        text.addWidget(detail)
        row.addLayout(text, 1)
        toggle = QCheckBox()
        toggle.setObjectName("switch")
        toggle.setAccessibleName(title)
        toggle.setToolTip(title)
        toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        toggle.setChecked(enabled)
        row.addWidget(toggle)
        self.body.addLayout(row)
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


class Preferences(Panel):
    def __init__(self, parent):
        super().__init__(parent, "偏好设置", "sliders-horizontal")
        self.setMinimumWidth(465)
        self.account_action = None
        self.account = QPushButton("校园账号")
        self.account.setAutoDefault(False)
        self.account_menu = Menu(self.account)
        self.account_menu.aboutToShow.connect(self.refresh_account)
        self.account.setMenu(self.account_menu)
        self.top.addWidget(self.account)
        self.info(
            "外观与动效会保存在本机。"
            if parent.model
            else "当前未配置模型。填写项目中的 .env 后重启应用。"
        )
        appearance = QHBoxLayout()
        appearance.addWidget(label("外观", 14, bold=True))
        appearance.addStretch()
        self.theme = QComboBox()
        self.theme.setAccessibleName("外观")
        for key, title in THEMES.items():
            self.theme.addItem(title, key)
        self.theme.setCurrentIndex(self.theme.findData(parent.appearance))
        appearance.addWidget(self.theme)
        self.body.addLayout(appearance)
        self.motion = self.setting("界面动效", "消息淡入与侧栏过渡", parent.motion)
        self.local = self.setting(
            "仅使用本地命令", "在这台电脑上查看资料、任务和学习偏好。", parent.local
        )
        self.local.setEnabled(bool(parent.model))
        self.recall = self.setting(
            "自动带入相关记忆",
            "带入已勾选的核心记忆和相关摘要。关闭后助手仍可按需查询。",
            parent.recall,
        )
        self.extract = self.setting(
            "回复后在后台学习",
            "模型会分析本轮问答、最近两轮摘录和允许使用的相关摘要。",
            parent.extract,
        )
        for box in (self.recall, self.extract):
            box.setDisabled(parent.local)
            self.local.toggled.connect(box.setDisabled)
        self.body.addSpacing(4)
        self.buttons("应用设置")

    def refresh_account(self):
        fill_account_menu(self.account_menu, self.parent().service.auth, self.choose_account)

    def choose_account(self, action):
        self.account_action = action
        self.reject()
