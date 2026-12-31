"""在校方要求额外验证期间展示本机实时画面，交互只来自用户。"""

from time import monotonic

from PySide6.QtCore import QEvent, QRectF, Qt, QTimer
from PySide6.QtGui import QImage, QKeySequence, QPainter
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFrame,
    QHBoxLayout,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.desktop.theme import ACCENT, MUTED, glyph, label


_KEYS = {
    Qt.Key.Key_Backspace: "Backspace",
    Qt.Key.Key_Delete: "Delete",
    Qt.Key.Key_Left: "ArrowLeft",
    Qt.Key.Key_Right: "ArrowRight",
    Qt.Key.Key_Home: "Home",
    Qt.Key.Key_End: "End",
    Qt.Key.Key_Tab: "Tab",
    Qt.Key.Key_Backtab: "Shift+Tab",
    Qt.Key.Key_Enter: "Enter",
    Qt.Key.Key_Return: "Enter",
}


class _VerificationCanvas(QWidget):
    """绘制与鼠标定位共用一个逻辑坐标矩形，边缘留白不接受点击。"""

    def __init__(self, view):
        super().__init__()
        self.view = view
        self._frame = None
        self.image = QImage()
        self.dragging = False
        self.last_move = 0.0
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName("校方验证页面")
        self.setMinimumSize(360, 230)

    def display(self, frame):
        if frame is self._frame:
            return
        self._frame = frame
        self.image = QImage.fromData(frame, "PNG") if frame else QImage()
        if self.image.isNull():
            self.dragging = False
        self.update()

    def _target(self):
        size = self.image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
        return QRectF(
            (self.width() - size.width()) / 2,
            (self.height() - size.height()) / 2,
            size.width(),
            size.height(),
        )

    def paintEvent(self, event):
        painter = QPainter(self)
        if self.image.isNull():
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, "正在打开校方验证页面…")
        else:
            painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(self._target(), self.image)

    def _point(self, event):
        if self.image.isNull() or self.view.finished:
            return None
        rect, pos = self._target(), event.position()
        inside = rect.left() <= pos.x() < rect.right() and rect.top() <= pos.y() < rect.bottom()
        if rect.isEmpty() or (not self.dragging and not inside):
            return None
        w, h = self.image.width(), self.image.height()
        x = int((pos.x() - rect.left()) * w / rect.width())
        y = int((pos.y() - rect.top()) * h / rect.height())
        return max(0, min(w - 1, x)), max(0, min(h - 1, y))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and (point := self._point(event)):
            self.dragging = True
            self.last_move = 0.0
            self.view.send("down", *point)

    def mouseMoveEvent(self, event):
        now = monotonic()
        if now - self.last_move >= 1 / 60 and (point := self._point(event)):
            self.last_move = now
            self.view.send("move", *point)

    def mouseReleaseEvent(self, event):
        if self.dragging and event.button() == Qt.MouseButton.LeftButton:
            if point := self._point(event):
                self.view.send("up", *point)
            self.dragging = False

    def wheelEvent(self, event):
        if point := self._point(event):
            delta = event.pixelDelta()
            if delta.isNull():
                delta = event.angleDelta()
            self.view.send("wheel", *point, -delta.x(), -delta.y())

    def event(self, event):
        # 拦截 Tab 和应用快捷键，避免 Qt 先移走焦点或触发主窗口操作。
        if event.type() == QEvent.Type.ShortcutOverride:
            event.accept()
            return True
        if event.type() == QEvent.Type.KeyPress:
            self._key(event)
            return True
        return super().event(event)

    def _key(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.window().reject()
            return
        if self.image.isNull() or self.view.finished:
            return
        if event.matches(QKeySequence.StandardKey.Paste):
            text = QApplication.clipboard().text()
        else:
            modifiers = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
            if modifiers & ~Qt.KeyboardModifier.ShiftModifier:
                return
            if key := _KEYS.get(event.key()):
                if modifiers and key not in ("Tab", "Shift+Tab"):
                    return
                if key == "Tab" and modifiers:
                    key = "Shift+Tab"
                self.view.send("key", key)
                return
            text = event.text()
        if text and text.isprintable() and text.isascii():
            self.view.send("text", text)


class SchoolVerificationDialog(QDialog):
    def __init__(self, parent, view):
        super().__init__(parent)
        self.view = view
        self.setWindowTitle("校园身份验证")
        area = self.screen().availableGeometry()
        self.resize(min(956, area.width() - 40), min(720, area.height() - 80))
        body = QVBoxLayout(self)
        body.setContentsMargins(20, 16, 20, 16)
        body.setSpacing(14)
        head = QHBoxLayout()
        head.addWidget(glyph("shield-check", ACCENT, 22))
        head.addWidget(label(self.windowTitle(), role="pageTitle"))
        head.addStretch()
        head.addWidget(label("authserver.szu.edu.cn", 13, MUTED))
        body.addLayout(head)
        card = QFrame(objectName="paymentLoading")
        inner = QVBoxLayout(card)
        inner.setContentsMargins(8, 8, 8, 8)
        self.canvas = _VerificationCanvas(view)
        inner.addWidget(self.canvas)
        body.addWidget(card, 1)
        footer = QHBoxLayout()
        hint = label("请本人在校方页面操作，验证完成后窗口会自动关闭。", 13, MUTED)
        hint.setWordWrap(True)
        footer.addWidget(hint, 1)
        self.cancel = QPushButton("取消")
        self.cancel.setAutoDefault(False)
        self.cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cancel.clicked.connect(self.reject)
        footer.addWidget(self.cancel)
        body.addLayout(footer)
        self.timer = QTimer(self, interval=40)
        self.timer.timeout.connect(self.refresh)

    def showEvent(self, event):
        super().showEvent(event)
        self.canvas.setFocus()
        self.timer.start()
        # 认证线程可能在 open() 的显示回调期间结束。下个事件循环再关窗。
        QTimer.singleShot(0, self, self.refresh)

    def refresh(self):
        if not self.timer.isActive():
            return
        if self.view.finished:
            self.accept()
        else:
            self.canvas.display(self.view.frame())

    def done(self, result):
        if not self.timer.isActive():
            return
        self.timer.stop()
        self.canvas.display(None)
        if self.view.finished:
            result = QDialog.DialogCode.Accepted
        else:
            self.view.cancel()
            result = QDialog.DialogCode.Rejected
        super().done(result)
