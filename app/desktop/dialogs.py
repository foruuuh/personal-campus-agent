"""本地查看、授权和运行状态窗口。界面文字均按纯文本展示。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QVBoxLayout,
    QWidget,
)

from app.desktop.theme import ACCENT, MUTED, glyph, label


class RecordTable(QTableWidget):
    """本地记录共用表头和空状态。空状态不占据数据行。"""

    def __init__(self, titles, *, stretch, symbol, empty):
        super().__init__(0, len(titles))
        self.setObjectName("memories")
        self.setHorizontalHeaderLabels(titles)
        self.verticalHeader().hide()
        self.verticalHeader().setDefaultSectionSize(43)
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


def confirm(parent, prompt):
    """回车、Esc 和关窗都不能意外批准一项记忆请求。"""
    sharing = prompt.startswith("将向模型发送")
    task = prompt.startswith(
        (
            "将向模型发送以下画像",
            "将向模型发送以下公文",
            "将以下公文标为",
            "将保存任务",
            "将删除 ",
            "将向模型发送已确认任务",
            "将向模型发送一条任务原话",
        )
    )
    deleting = prompt.startswith(("将删除", "将清除"))
    action = "确认共享" if sharing else "确认清除" if deleting else "确认保存"
    if deleting and task:
        action = "确认删除"
    shuttle = prompt.startswith(("开启荔园小巴提醒", "取消荔园小巴提醒"))
    if shuttle:
        action = "开启提醒" if prompt.startswith("开启") else "取消提醒"
    dialog = Panel(parent, "请核对本次操作", "shield-check")
    preview = QPlainTextEdit(prompt)
    preview.setObjectName("record")
    preview.setReadOnly(True)
    preview.setMinimumWidth(380)
    preview.setFixedHeight(260 if task else 135)
    dialog.body.addWidget(preview)
    dialog.info(
        "提醒仅在应用运行且电脑唤醒时有效。可在侧栏「荔园小巴」查看或取消。"
        if shuttle
        else "仅本轮读取这条跨会话原话。相关回答保存在本机，不会自动用于后续对话。"
        if task and sharing
        else "操作结果会保存在当前会话。涉及多项时，请一次核对整份清单。"
        if task
        else "本轮会把这些资料发给模型。回复中提到的内容可能随本会话上下文或摘要再次发送。"
        if sharing
        else "此次修改会影响本机保存的长期记忆或当日设置。"
    )
    if (
        not shuttle
        and not task
        and not parent.page.temporary
        and parent.worker
        and not parent.worker.local
    ):
        dialog.info("这项授权与聊天历史分开管理。本轮完整问答仍会保存在本机。")
    dialog.buttons(action, deleting)
    approved = dialog.exec() == QDialog.DialogCode.Accepted
    dialog.deleteLater()
    return approved


class Preferences(Panel):
    def __init__(self, parent):
        super().__init__(parent, "偏好设置", "sliders-horizontal")
        self.setMinimumWidth(465)
        self.info(
            f"当前模型为 {parent.model}。以下设置在本次运行中生效。"
            if parent.model
            else "当前未配置模型。填写项目中的 .env 后重启应用。"
        )
        self.local = self.setting(
            "仅使用本地命令", "在这台电脑上查看资料、任务和学习偏好。", parent.local
        )
        self.local.setEnabled(bool(parent.model))
        self.recall = self.setting(
            "自动检索个人记忆",
            "按当前话题使用相关资料和偏好。标为「仅本机」的条目不会参与检索。",
            parent.recall,
        )
        self.extract = self.setting(
            "自动提取长期记忆",
            "模型可能单独接收本轮消息。可在「个人记忆 → 核心与整理」管理偏好学习与低敏兴趣、技能的自动保存。",
            parent.extract,
        )
        for box in (self.recall, self.extract):
            box.setDisabled(parent.local)
            self.local.toggled.connect(box.setDisabled)
        self.body.addSpacing(4)
        self.buttons("应用设置")
