"""桌面端共享外观。QSS、Qt 调色板、文字和图标共用同一组语义色。"""

from functools import cache
from html import escape
from pathlib import Path
from string import Template

import qtawesome as qta
from PySide6.QtCore import QByteArray, QDir, QEvent, QPoint, QRect, QSettings, QSize, Qt
from PySide6.QtGui import (
    QAction,
    QColor,
    QFont,
    QIcon,
    QImageReader,
    QKeySequence,
    QPainter,
    QPainterPath,
    QPalette,
    QPixmap,
)
from PySide6.QtSvgWidgets import QSvgWidget
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QCalendarWidget,
    QComboBox,
    QLabel,
    QListWidget,
    QProxyStyle,
    QToolButton,
    QToolTip,
    QWidget,
)

HERE = Path(__file__).parent / "assets"
# accent 取自校徽原图。底色保持中性，红色只用在操作、选中项和用户消息上。
LIGHT = {
    "ink": "#222225",
    "canvas": "#fdfdfd",
    "rail": "#f7f7f8",
    "scroll": "#d4d4d8",
    "focus": "#a9a9b0",
    "surface": "#ffffff",
    "raised": "#ffffff",
    "subtle": "#f3f3f5",
    "accent": "#950741",
    "hover": "#75052f",
    "brand": "#f8eaef",
    "brand_deep": "#f0d8e0",
    "brand_line": "#d79bb0",
    "soft": "#efeff1",
    "selection": "#e4e4e8",
    "muted": "#66666d",
    "placeholder": "#707077",
    "line": "#e8e8eb",
    "control": "#8f8f96",
    "secondary": "#73737a",
    "warning": "#806044",
    "danger": "#984a36",
    "danger_hover": "#7a3829",
    "danger_surface": "#f6ede8",
    "favorite": "#80651e",
    "guide": "#f6f0e1",
    "shadow": "#2a2a30",
    "tip": "#3a3a40",
    "tipText": "#fbfbfc",
    "reverse": "#3b6475",
    "success": "#337450",
    "fill": "#950741",
    "inverse": "#ffffff",
}
DARK = {
    "ink": "#ececef",
    "canvas": "#18181a",
    "rail": "#1f1f22",
    "scroll": "#4a4a50",
    "focus": "#77777f",
    "surface": "#242427",
    "raised": "#4c4c53",
    "subtle": "#2d2d31",
    "accent": "#f58fb0",
    "hover": "#c02a62",
    "brand": "#3f1f2b",
    "brand_deep": "#522736",
    "brand_line": "#8a3f58",
    "soft": "#333338",
    "selection": "#404046",
    "muted": "#b9b9c0",
    "placeholder": "#a3a3aa",
    "line": "#39393e",
    "control": "#85858c",
    "secondary": "#a8a8af",
    "warning": "#efc589",
    "danger": "#f5a591",
    "danger_hover": "#b65443",
    "danger_surface": "#4a302d",
    "favorite": "#eac887",
    "guide": "#40352a",
    "shadow": "#08080a",
    "tip": "#45454b",
    "tipText": "#f7f7f9",
    "reverse": "#92cadd",
    "success": "#89d2a9",
    "fill": "#a91650",
    "inverse": "#ffffff",
}
# 校园线稿自成一套暖色，主色与校徽一致。
ART_LIGHT = {
    "#913956": "#950741",
    "#b48194": "#b48194",
    "#e8d8df": "#e8d8df",
    "#f2e8ec": "#f2e8ec",
    "#f3ecd9": "#f3ecd9",
    "#faf9f9": LIGHT["canvas"],
    "#ffffff": LIGHT["surface"],
}
ART_DARK = {
    "#913956": "#f58fb0",
    "#b48194": "#ba7b90",
    "#e8d8df": "#553543",
    "#f2e8ec": "#442c37",
    "#f3ecd9": "#40352a",
    "#faf9f9": DARK["canvas"],
    "#ffffff": DARK["surface"],
}
COLORS = LIGHT.copy()
_ROLES = {
    v: k for palette in (LIGHT, DARK) for k, v in palette.items() if k not in ("inverse", "fill", "raised")
}
_ICONS = {}
THEMES = {"system": "跟随系统", "light": "浅色", "dark": "深色"}


class CampusStyle(QProxyStyle):
    """沿用 Qt 的悬停时序、自动收起和键盘操作。"""

    def polish(self, target):
        if isinstance(target, QAbstractButton) and target.objectName() in ("nav", "newChat"):
            target.installEventFilter(self)
        # 透明背景要在原生窗口创建前设置。不要改动地图或支付页的弹窗。
        if isinstance(target, QWidget) and not target.testAttribute(
            Qt.WidgetAttribute.WA_WState_Created
        ):
            kind = target.windowType()
            tooltip = kind == Qt.WindowType.ToolTip and isinstance(target, QLabel)
            dropdown = kind == Qt.WindowType.Popup and isinstance(target.parentWidget(), QComboBox)
            if tooltip:
                # 系统按矩形窗口投影，圆角外会多出一圈灰框。
                target.setWindowFlags(
                    target.windowFlags()
                    | Qt.WindowType.FramelessWindowHint
                    | Qt.WindowType.NoDropShadowWindowHint
                )
            if tooltip or dropdown:
                target.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        return super().polish(target)

    def eventFilter(self, target, event):
        if (
            event.type() == QEvent.Type.ToolTip
            and isinstance(target, QAbstractButton)
            and target.toolTip()
        ):
            _sidebar_tip(target)
            return True
        return super().eventFilter(target, event)


def _sidebar_tip(button):
    """让提示与当前行对齐，避免覆盖下一项。Qt 在连续悬停时会复用同一个提示窗。"""
    row = QRect(button.mapToGlobal(QPoint()), button.size())
    anchor = QPoint(row.right(), row.center().y())
    screen = QApplication.screenAt(anchor) or button.screen()
    area = screen.availableGeometry().adjusted(6, 6, -6, -6)
    QToolTip.showText(anchor, button.toolTip(), button, button.rect())
    for tip in QApplication.topLevelWidgets():
        if not (
            isinstance(tip, QLabel)
            and tip.windowType() == Qt.WindowType.ToolTip
            and tip.isVisible()
            and tip.text() == button.toolTip()
        ):
            continue
        x = row.right() + 24
        if x + tip.width() > area.right():
            x = row.left() - 12 - tip.width()
        y = row.center().y() - tip.height() // 2
        tip.move(
            max(area.left(), min(x, area.right() - tip.width() + 1)),
            max(area.top(), min(y, area.bottom() - tip.height() + 1)),
        )
        break


def tip_text(text: str) -> str:
    """长提示利用 Qt 自带的自动折行，外部文本始终按字面展示。"""
    if len(text) <= 24 and "<" not in text:
        return text
    return "<qt>" + escape(text).replace("\n", "<br>") + "</qt>"


def preferences():
    return QSettings("SZUCampusAgent", "Desktop")


def appearance():
    mode = preferences().value("appearance", "system")
    return mode if mode in THEMES else "system"


def _role(value):
    return _ROLES.get(value, value)


def tone(value):
    return COLORS.get(_role(value), value)


def tint(item, color, background="transparent", extra=""):
    item.setProperty("tones", [_role(color), _role(background), extra])
    item.setStyleSheet(f"color:{tone(color)};background:{tone(background)};{extra}")


def tint_links(item, markup):
    item.setProperty("linkMarkup", markup)
    item.setText(
        f"<style>a {{ color: {COLORS['accent']}; text-decoration: none; }}"
        f"code {{ background: {COLORS['subtle']}; }}</style>{markup}"
    )


def style_calendar(calendar: QCalendarWidget):
    """Qt 的周末和翻月图标由日历自己绘制，默认不跟随主题色。"""
    for day in (Qt.DayOfWeek.Saturday, Qt.DayOfWeek.Sunday):
        fmt = calendar.weekdayTextFormat(day)
        fmt.setForeground(QColor(COLORS["accent"]))
        calendar.setWeekdayTextFormat(day, fmt)
    for name, symbol in (("prevmonth", "caret-left"), ("nextmonth", "caret-right")):
        if button := calendar.findChild(QToolButton, "qt_calendar_" + name):
            button.setIcon(icon(symbol))
            button.setIconSize(QSize(16, 16))


class CampusArt(QSvgWidget):
    """概览与登录共用同一份校园线稿，跟随窗口主题切换色板。"""

    def __init__(self):
        super().__init__()
        self.recolor()

    def recolor(self):
        svg = (HERE / "welcome.svg").read_text(encoding="utf-8")
        for source, shade in (ART_DARK if COLORS["ink"] == DARK["ink"] else ART_LIGHT).items():
            svg = svg.replace(source, shade)
        self.load(QByteArray(svg.encode()))
        self.renderer().setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)


def _recolor(window):
    for art in window.findChildren(CampusArt):
        art.recolor()
    for item in window.findChildren(QLabel):
        if markup := item.property("linkMarkup"):
            tint_links(item, markup)
        if shades := item.property("tones"):
            tint(item, *shades)
        if g := item.property("glyph"):
            name, color, size = g
            item.setPixmap(icon(name, color).pixmap(QSize(size, size), item.devicePixelRatioF()))

    def recolor_icon(item):
        if binding := _ICONS.get(item.icon().cacheKey()):
            item.setIcon(icon(*binding))

    for kind in (QAbstractButton, QAction):
        for item in window.findChildren(kind):
            recolor_icon(item)
    for view in window.findChildren(QListWidget):
        for row in range(view.count()):
            recolor_icon(view.item(row))
    for calendar in window.findChildren(QCalendarWidget):
        style_calendar(calendar)
    for child in window.findChildren(QWidget, "chatAnswer"):
        child.recolor_code()


INK = COLORS["ink"]
ACCENT = COLORS["accent"]
MUTED = COLORS["muted"]
DANGER = COLORS["danger"]
HEADER_HEIGHT = 64
CHAT_FONT_PX = 14


def shortcut(key: str) -> str:
    return QKeySequence("Ctrl+" + key).toString(QKeySequence.SequenceFormat.NativeText)


@cache
def school_icon() -> QIcon:
    # 深圳大学「深大标识」原图，https://www.szu.edu.cn/xxgk/sdbs.htm
    # 在 900 × 620 的标识说明图中只显示校徽区域，保留原色、比例和透明度。
    reader = QImageReader(str(HERE / "szu-identity.png"))
    reader.setClipRect(QRect(278, 113, 300, 300))
    seal = reader.read()
    if seal.isNull():
        raise RuntimeError("无法读取深圳大学校徽")
    # 圆形头像框，避免聊天背景上露出标识说明页的白色四角。
    frame = QPixmap(seal.size())
    frame.fill(Qt.GlobalColor.transparent)
    circle = QPainterPath()
    circle.addEllipse(seal.rect())
    with QPainter(frame) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipPath(circle)
        painter.drawImage(0, 0, seal)
    return QIcon(frame)


def school_badge(size: int) -> QLabel:
    badge = QLabel()
    badge.setAccessibleName("深圳大学校徽")
    badge.setFixedSize(size, size)
    badge.setPixmap(school_icon().pixmap(QSize(size, size), badge.devicePixelRatioF()))
    return badge


def apply_theme(window: QWidget, mode="light"):
    """只作用于本窗口及其子控件，保留内嵌校方网页自己的样式。"""
    dark = mode == "dark" or (
        mode == "system" and QApplication.styleHints().colorScheme() == Qt.ColorScheme.Dark
    )
    COLORS.update(DARK if dark else LIGHT)
    window.setProperty("dark", dark)
    palette = window.palette()
    role = QPalette.ColorRole
    for key, color in {
        role.Window: "canvas",
        role.Base: "surface",
        role.AlternateBase: "subtle",
        role.Button: "surface",
        role.WindowText: "ink",
        role.ButtonText: "ink",
        role.Text: "ink",
        role.PlaceholderText: "placeholder",
        role.Highlight: "brand_deep",
        role.HighlightedText: "ink",
        role.ToolTipBase: "tip",
        role.ToolTipText: "tipText",
        role.Accent: "accent",
        role.Link: "accent",
        role.LinkVisited: "hover",
    }.items():
        palette.setColor(key, QColor(COLORS[color]))
    for key in (role.Text, role.WindowText, role.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, key, QColor(COLORS["secondary"]))
    window.setPalette(palette)
    base = HERE / "style.qss"
    sheets = [base, *sorted(p for p in HERE.glob("*.qss") if p != base)]
    sheet = Template("\n".join(p.read_text(encoding="utf-8") for p in sheets))
    styles = sheet.substitute(COLORS, chatFont=f"{CHAT_FONT_PX}px")
    # 资源路径交给 Qt 解析，避免 Windows 盘符、空格或括号破坏 QSS 的 url()。
    QDir.setSearchPaths("campus", [str(HERE.resolve())])
    window.setStyleSheet(styles)
    _recolor(window)


def icon(name: str, color: str = MUTED):
    active = COLORS["ink"] if _role(color) in ("muted", "ink") else tone(color)
    result = qta.icon(
        "ph." + name, color=tone(color), color_active=active, color_disabled=COLORS["control"]
    )
    _ICONS[result.cacheKey()] = name, _role(color)
    return result


def label(text: str, size=14, color=INK, *, bold=False, role=None):
    item = QLabel(text)
    item.setTextFormat(Qt.TextFormat.PlainText)
    font = item.font()
    font.setPixelSize(size)
    font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
    item.setFont(font)
    if role:
        item.setObjectName(role)
    else:
        tint(item, color)
    return item


def glyph(name, color=MUTED, size=20):
    view = QLabel()
    view.setProperty("glyph", [name, _role(color), size])
    view.setPixmap(icon(name, color).pixmap(QSize(size, size), view.devicePixelRatioF()))
    view.setFixedSize(size, size)
    return view
