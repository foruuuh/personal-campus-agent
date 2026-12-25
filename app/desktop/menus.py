"""桌面菜单。编辑动作由 Qt 原控件执行，菜单只负责呈现和分组。"""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QApplication,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QTextBrowser,
)

from app.desktop.theme import ACCENT, DANGER, MUTED, icon


_EDIT_ITEMS = {
    "edit-undo": ("撤销", "arrow-u-up-left"),
    "edit-redo": ("重做", "arrow-u-up-right"),
    "edit-cut": ("剪切", "scissors"),
    "edit-copy": ("复制", "copy"),
    "edit-paste": ("粘贴", "clipboard-text"),
    "edit-delete": ("删除", "trash"),
    "select-all": ("全选", "selection-all"),
    "link-copy": ("复制链接", "link"),
}


def _decorate(action, symbol, color=MUTED):
    action.setIcon(icon(symbol, color))
    # macOS 默认可能隐藏菜单图标，只对当前动作开启。
    action.setIconVisibleInMenu(True)


class Menu(QMenu):
    def __init__(self, parent):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setMinimumWidth(196)
        self.setSeparatorsCollapsible(True)

    def item(self, text, symbol, run=None, *, hint="", danger=False):
        action = self.addAction(text + ("\t" + hint if hint else ""))
        _decorate(action, symbol, DANGER if danger else MUTED)
        if run is not None:
            action.triggered.connect(run)
        return action

    def group(self, title):
        group = Menu(self)
        group.setTitle(title.replace("&", "&&"))
        self.addMenu(group)
        _decorate(group.menuAction(), "folder", ACCENT)
        return group

    def open_at(self, pos):
        """一次性的右键菜单。避免在流式输出期间开启嵌套事件循环。"""
        self.aboutToHide.connect(self.deleteLater)
        self.popup(pos)


def _reply_owner(widget):
    while widget is not None:
        if hasattr(widget, "add_reply_actions"):
            return widget if widget.text and widget.toolbar.isEnabled() else None
        if widget.isWindow():
            break
        widget = widget.parentWidget()
    return None


def edit_menu(field, pos):
    """保留原始 QAction 的槽、系统快捷键以及密码框的复制限制。"""
    menu = Menu(field)
    if isinstance(field, QLineEdit):
        standard = field.createStandardContextMenu()
    else:
        standard = field.createStandardContextMenu(pos)
    # 原菜单持有 QAction，必须与弹出菜单同时存活。
    standard.setParent(menu, standard.windowFlags())
    standard.hide()
    owner = _reply_owner(field) if field.isReadOnly() else None
    for entry in standard.actions():
        key = entry.objectName()
        if key == "link-copy" and not entry.isEnabled():
            continue
        if key == "edit-copy" and field.isReadOnly() and not isinstance(field, QLineEdit):
            if entry.isEnabled():
                _localize(entry, "复制选中内容")
                menu.addAction(entry)
            if owner:
                menu.item("复制完整回复", "copy-simple", owner.copy)
            elif not entry.isEnabled():
                menu.item(
                    "复制全文",
                    "copy",
                    lambda: QApplication.clipboard().setText(field.toPlainText()),
                ).setEnabled(not field.document().isEmpty())
            continue
        elif key in _EDIT_ITEMS:
            _localize(entry)
        if not owner or not entry.isSeparator():
            menu.addAction(entry)
    if owner:
        owner.add_reply_actions(menu, include_copy=False)
    return menu


def _localize(entry, title=None):
    name, symbol = _EDIT_ITEMS[entry.objectName()]
    _, sep, hint = entry.text().partition("\t")
    entry.setText((title or name) + sep + hint)
    _decorate(entry, symbol)


def use_step_menu(box):
    """日期、时间和数字框沿用 Qt 对选中字段的步进能力。"""
    box.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def show(pos):
        menu = edit_menu(box.lineEdit(), pos)
        if not box.isReadOnly():
            menu.addSeparator()
            flags = box.stepEnabled()
            menu.item("增加", "plus", box.stepUp).setEnabled(
                bool(flags & box.StepEnabledFlag.StepUpEnabled)
            )
            menu.item("减少", "minus", box.stepDown).setEnabled(
                bool(flags & box.StepEnabledFlag.StepDownEnabled)
            )
        menu.open_at(box.mapToGlobal(pos))

    box.customContextMenuRequested.connect(show)


class _EditMenu:
    def contextMenuEvent(self, event):
        edit_menu(self, event.pos()).open_at(event.globalPos())
        event.accept()


class LineEdit(_EditMenu, QLineEdit):
    pass


class PlainEdit(_EditMenu, QPlainTextEdit):
    pass


class TextBrowser(_EditMenu, QTextBrowser):
    pass


def selectable(label):
    """可选中的消息气泡、表格和时间轴文字使用相同的操作菜单。"""
    label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    label.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)

    def show(pos):
        menu = Menu(label)
        owner = _reply_owner(label)
        question = label.objectName() == "question"
        selection = label.selectedText()
        if selection:
            menu.item("复制选中内容", "copy", lambda: QApplication.clipboard().setText(selection))
        if question or not selection:
            menu.item(
                "复制消息" if question else "复制文本",
                "copy-simple",
                lambda: QApplication.clipboard().setText(label.text()),
            )
        menu.item(
            "全选",
            "selection-all",
            lambda: label.setSelection(0, len(label.text().encode("utf-16-le")) // 2),
        )
        if question:
            menu.addSeparator()
            menu.item(
                "重新编辑", "pencil-simple", lambda: append_draft(label.window(), label.text())
            )
        elif owner:
            owner.add_reply_actions(menu)
        menu.open_at(label.mapToGlobal(pos))

    label.customContextMenuRequested.connect(show)


def append_draft(window, text):
    editor = window.editor
    if editor.toPlainText().strip():
        editor.appendPlainText(text)
        editor.setFocus()
    else:
        window.compose(text)
