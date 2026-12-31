"""每日简报的只读预览与投递偏好。每条可回到真实来源。"""

from dataclasses import replace

from PySide6.QtCore import Qt, QTime
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QTimeEdit,
    QVBoxLayout,
    QWidget,
)

from app.desktop.dialogs import Panel, button
from app.desktop.menus import use_step_menu
from app.desktop.theme import ACCENT, MUTED, glyph, icon, label


class BriefingSettings(Panel):
    def __init__(self, parent, options, local):
        super().__init__(parent, "简报设置", "sliders-horizontal")
        self.setMinimumWidth(454)
        self.options = options
        self.enabled = self.setting(
            "每日简报", "每天提醒一次，错过时在当天打开应用后补发。", options.enabled
        )
        time_line = QHBoxLayout()
        time_line.addWidget(label("提醒时间", 14, bold=True))
        time_line.addStretch()
        self.time = QTimeEdit(QTime(options.hour, options.minute))
        self.time.setDisplayFormat("HH:mm")
        self.time.setAccessibleName("提醒时间")
        self.time.setMinimumWidth(110)
        use_step_menu(self.time)
        time_line.addWidget(self.time)
        self.body.addLayout(time_line)
        self.model = self.setting(
            "智能排序",
            "本地模式下暂停模型请求。"
            if local
            else "每天最多一次，将候选公文标题、待办标题、截止时间、优先级和可共享的个人目标发送给当前模型，可能产生费用。",
            options.use_model,
        )
        self.model.setEnabled(not local or options.use_model)
        self.desktop = self.setting(
            "系统通知", "同时尝试发送系统通知，只显示条数。", options.desktop_alerts
        )
        for control in (self.time, self.desktop):
            control.setEnabled(options.enabled)
            self.enabled.toggled.connect(control.setEnabled)
        self.buttons("保存设置")

    def values(self):
        time = self.time.time()
        return replace(
            self.options,
            enabled=self.enabled.isChecked(),
            hour=time.hour(),
            minute=time.minute(),
            use_model=self.model.isChecked(),
            desktop_alerts=self.desktop.isChecked(),
        )


def _line(text, size, color):
    line = label(text, size, color)
    line.setWordWrap(True)
    line.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    return line


class BriefingEntry(QPushButton):
    def __init__(self, entry):
        super().__init__(objectName="briefingEntry")
        policy = QSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        policy.setHeightForWidth(True)
        self.setSizePolicy(policy)
        self.setAutoDefault(False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        item = entry.item
        symbol, kind, tone = {
            "task": ("calendar-check", "待办", ACCENT),
            "notice": ("bell", "公文通", "reverse"),
            "goal": ("target", "个人目标", "success"),
        }[item.kind]
        self.setAccessibleName(f"查看{kind} · {item.title}")
        self.setAccessibleDescription("。".join(filter(None, (item.detail, entry.reason))))
        row = QHBoxLayout(self)
        row.setContentsMargins(16, 14, 14, 14)
        row.setSpacing(12)
        mark = glyph(symbol, tone, 19)
        mark.setObjectName("briefingMark")
        mark.setProperty("kind", item.kind)
        mark.setFixedSize(36, 36)
        mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
        row.addWidget(mark, 0, Qt.AlignmentFlag.AlignTop)
        body = QVBoxLayout()
        body.setSpacing(5)
        header = QHBoxLayout()
        header.setSpacing(9)
        header.addWidget(label(kind, 12, tone, bold=True))
        if item.detail:
            header.addWidget(_line(item.detail, 12, MUTED), 1)
        else:
            header.addStretch()
        body.addLayout(header)
        title = label(item.title, 15, bold=True)
        title.setWordWrap(True)
        title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        body.addWidget(title)
        if entry.reason:
            body.addWidget(_line(entry.reason, 13, MUTED))
        if entry.goal:
            body.addWidget(_line("关联目标  ·  " + entry.goal.title, 12, "success"))
        row.addLayout(body, 1)
        row.addWidget(glyph("caret-right", MUTED, 15))
        for child in self.findChildren(QWidget):
            child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def sizeHint(self):
        return self.layout().sizeHint() if self.layout() else super().sizeHint()

    def minimumSizeHint(self):
        return self.layout().minimumSize() if self.layout() else super().minimumSizeHint()

    def heightForWidth(self, width):
        return self.layout().totalHeightForWidth(width)


class BriefingPanel(Panel):
    def __init__(self, parent):
        super().__init__(parent, "每日简报", "sun-horizon")
        self.resize(620, min(665, max(460, parent.height() - 80)))
        self.setMinimumWidth(480)
        self.target = None
        self.settings = button(self.top, "简报设置", self.configure)
        self.settings.setIcon(icon("sliders-horizontal"))
        info = QHBoxLayout()
        self.summary = label("正在整理今天值得关注的事…", 13, MUTED)
        self.summary.setWordWrap(True)
        info.addWidget(self.summary, 1)
        self.mode = label("", 12, role="counter")
        self.mode.hide()
        info.addWidget(self.mode)
        self.body.addLayout(info)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body.addWidget(self.scroll, 1)
        foot = QHBoxLayout()
        self.source = _line("", 12, MUTED)
        foot.addWidget(self.source, 1)
        button(foot, "关闭", self.accept)
        self.body.addLayout(foot)

    def configure(self):
        self.parent().briefing.configure(self)

    def choose(self, item):
        self.target = item
        self.accept()

    def display(self, digest):
        day = digest.day
        summary = f"{day.month} 月 {day.day} 日  星期{'一二三四五六日'[day.weekday()]}"
        if digest.entries:
            summary += f"    ·    {len(digest.entries)} 项值得关注"
        self.summary.setText(summary)
        self.mode.setText("智能排序" if digest.smart else "本机整理")
        self.mode.show()
        content = QWidget()
        rows = QVBoxLayout(content)
        rows.setContentsMargins(0, 0, 4, 0)
        rows.setSpacing(10)
        if not digest.entries:
            rows.addStretch()
            mark = glyph("sun-horizon", ACCENT, 26)
            mark.setFixedSize(52, 52)
            mark.setObjectName("emptyMark")
            mark.setAlignment(Qt.AlignmentFlag.AlignCenter)
            rows.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
            rows.addWidget(label("今天暂无提醒", 16, bold=True), 0, Qt.AlignmentFlag.AlignHCenter)
            rows.addWidget(
                label("可在「个人记忆 → 关于我」添加全局目标。", 13, MUTED),
                0,
                Qt.AlignmentFlag.AlignHCenter,
            )
        for entry in digest.entries:
            card = BriefingEntry(entry)
            card.clicked.connect(lambda _=False, item=entry.item: self.choose(item))
            rows.addWidget(card)
        rows.addStretch()
        self.scroll.setWidget(content)
        if not digest.personalized:
            note = "公文推荐已关闭"
        elif digest.last_sync:
            note = f"公文同步于 {digest.last_sync:%m/%d %H:%M}  ·  详情以原文为准"
        else:
            note = "公文通尚未完整同步，仅参考本机已有资料。"
        self.source.setText(note)
