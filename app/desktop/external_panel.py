"""外部工具侧栏。放行哪些工具由 mcp.json 决定，这里只管开关和连接状态。"""

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFrame, QHBoxLayout, QMessageBox, QScrollArea, QVBoxLayout, QWidget

from app.core.budget import BASE_DIR
from app.desktop.dialogs import SettingSwitch
from app.desktop.theme import ACCENT, HEADER_HEIGHT, MUTED, glyph, label
from app.desktop.widgets import button

GUIDE = BASE_DIR / "docs" / "mcp.md"


def _note(text):
    line = label(text, 12, MUTED)
    line.setWordWrap(True)
    return line


class _Service(QWidget):
    """一个服务的总开关、连接状态和可选功能。"""

    def __init__(self, link, change):
        super().__init__()
        config = link.config
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(2)
        self.switch = SettingSwitch(config.title or link.name, config.summary, config.enabled)
        self.switch.toggled.connect(lambda on: change(self.switch, on))
        column.addWidget(self.switch)
        line = QHBoxLayout()
        line.setContentsMargins(11, 0, 10, 6)
        line.setSpacing(7)
        self.dot = glyph("circle-fill", MUTED, 8)
        line.addWidget(self.dot, 0, Qt.AlignmentFlag.AlignVCenter)
        self.state = _note("")
        line.addWidget(self.state, 1)
        column.addLayout(line)
        self.features = []
        for index, feature in enumerate(config.features):
            item = SettingSwitch(feature.title, feature.hint, feature.enabled)
            item.toggled.connect(lambda on, s=item, i=index: change(s, on, i))
            column.addWidget(item)
            self.features.append(item)

    def display(self, text, tone, enabled):
        if self.state.text() != text:
            self.state.setText(text)
        if self.dot.property("tone") != tone:
            self.dot.setProperty("tone", tone)
            self.dot.setProperty("glyph", ["circle-fill", tone, 8])
            self.dot.setPixmap(glyph("circle-fill", tone, 8).pixmap())
        for item in self.features:
            item.setEnabled(enabled)


class ExternalShelf(QFrame):
    closeRequested = Signal()
    changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent, objectName="memoryShelf")
        self.service = None
        self.local = False
        self.rows = {}
        layout = QVBoxLayout(self)
        # 左侧留出 1px，标题栏不盖住分隔线。
        layout.setContentsMargins(1, 0, 0, 0)
        layout.setSpacing(0)
        header = QFrame(objectName="memoryHeader")
        header.setFixedHeight(HEADER_HEIGHT)
        top = QHBoxLayout(header)
        top.setContentsMargins(20, 0, 12, 0)
        top.setSpacing(9)
        top.addWidget(glyph("puzzle-piece", ACCENT, 21))
        top.addWidget(label("外部工具", role="memoryTitle"))
        top.addStretch()
        self.close_button = button("x", "", "收起外部工具", self.closeRequested.emit, color=MUTED)
        top.addWidget(self.close_button)
        layout.addWidget(header)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        layout.addWidget(self.scroll, 1)
        self.add = button(
            "plus",
            "添加其他服务",
            "打开接入说明",
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(str(GUIDE))),
            role="memoryManage",
            color=MUTED,
            size=17,
        )
        self.add.setVisible(GUIDE.exists())
        footer = QHBoxLayout()
        footer.setContentsMargins(12, 6, 12, 12)
        footer.addWidget(self.add)
        footer.addStretch()
        layout.addLayout(footer)
        self.timer = QTimer(self, interval=400)
        self.timer.timeout.connect(self.refresh)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.closeRequested.emit()
            return
        super().keyPressEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def reload(self, service, *, local=False):
        self.service, self.local = service, local
        self.rows = {}
        page = QWidget()
        items = QVBoxLayout(page)
        items.setContentsMargins(10, 2, 10, 16)
        items.setSpacing(14)

        def add_note(text):
            line = _note(text)
            line.setContentsMargins(11, 0, 11, 0)
            items.addWidget(line)

        add_note("助手回答时可以使用这些第三方服务。查询内容会发送给对方。")
        for link in service.links:
            row = _Service(link, lambda s, on, f=None, name=link.name: self.change(name, s, on, f))
            self.rows[link.name] = row
            items.addWidget(row)
        if not service.links and not service.problems:
            add_note("还没有可用的服务。")
        for name, reason in service.problems.items():
            add_note(f"{name} 的配置有误，已跳过。{reason}")
        items.addStretch()
        self.scroll.setWidget(page)
        self.refresh()

    def set_local(self, local):
        self.local = local
        self.refresh()

    def refresh(self):
        for link in self.service.links if self.service else ():
            self.rows[link.name].display(*self.describe(link), link.config.enabled)

    def describe(self, link):
        if not link.config.enabled:
            return "未开启", "control"
        if self.local:
            return "本地模式下不使用", "control"
        if link.state == "ready":
            return ("已连接", "success") if link.tools else ("已连接，但没有可用的功能", "warning")
        if link.state == "failed":
            return f"{link.problem}，不影响正常聊天", "danger"
        slow = "首次可能需要一两分钟" if not link.config.url else ""
        return "正在连接…" + slow, "warning"

    def change(self, name, switch, enabled, feature=None):
        try:
            self.service.set_enabled(name, enabled, feature=feature)
        except (OSError, ValueError):
            with QSignalBlocker(switch):
                switch.setChecked(not enabled)
            QMessageBox.warning(self, "未能保存", "无法写入 mcp.json，请检查文件内容和权限后重试。")
        self.refresh()
        self.changed.emit()
