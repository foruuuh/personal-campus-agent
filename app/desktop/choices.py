"""聊天中的短选项。使用实际字体宽度换行，追问只追加到草稿。"""

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QFrame, QPushButton, QSizePolicy

from app.desktop.menus import append_draft
from app.desktop.theme import ACCENT, icon, tip_text


class Choices(QFrame):
    """跟随聊天列的可用宽度换行，避免挤压时段和价格。"""

    def __init__(self):
        super().__init__()
        self.buttons = []
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

    def add(self, text, callback, *, detail="", symbol="", role="venueChoice"):
        button = QPushButton(text.replace("&", "&&"), self, objectName=role)
        button.setProperty("caption", text)
        if symbol:
            button.setIcon(icon(symbol, ACCENT))
        button.setAccessibleName(detail or text)
        button.setToolTip(tip_text(detail or text))
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(callback)
        self.buttons.append(button)
        self.updateGeometry()

    @staticmethod
    def _fit(button, width):
        # 按实际平台字体及按钮内边距计算换行，按钮仍向编辑器传递原始文字。
        text = button.property("caption")
        button.setText(text.replace("&", "&&"))
        if button.sizeHint().width() <= width:
            return
        font = button.fontMetrics()
        room = width - button.sizeHint().width() + font.horizontalAdvance(text)
        lines = [""]
        for char in text:
            if lines[-1] and font.horizontalAdvance(lines[-1] + char) > room:
                lines.append("")
            lines[-1] += char
        button.setText("\n".join(lines).replace("&", "&&"))

    def _wrap(self, width, *, place=False):
        x = y = height = 0
        for button in self.buttons:
            if place:
                self._fit(button, width)
            hint = button.sizeHint()
            if x and x + hint.width() > width:
                y += height + 6
                x = height = 0
            if place:
                button.setGeometry(x, y, min(width, hint.width()), hint.height())
            x += hint.width() + 7
            height = max(height, hint.height())
        return y + height

    def sizeHint(self):
        return QSize(0, self._wrap(self.width()))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self._wrap(self.width(), place=True) != self.height():
            self.updateGeometry()


class Followups(Choices):
    """按钮的文字不参与解析，点击后仍需用户检查、发送。"""

    def __init__(self, prompts):
        super().__init__()
        for text in prompts:
            self.add(
                text,
                lambda _, q=text: append_draft(self.window(), q),
                detail=f"填入输入框  ·  {text}",
                symbol="arrow-bend-up-left",
                role="askNext",
            )
