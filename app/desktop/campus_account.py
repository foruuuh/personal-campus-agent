"""校园统一身份认证的登录表单和一次性验证码输入。"""

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
)

from app.desktop.menus import LineEdit, Menu
from app.desktop.dialogs import Panel, fill_account_menu
from app.desktop.theme import MUTED, icon, tip_text
from app.services import CampusSystem, Credentials, SavedLogin, StorageError
from app.services.auth import CampusAuthError
from app.services.accounts import credential_store_name


class LoginDialog(Panel):
    def __init__(self, parent, *, remembered=False, switching=False):
        super().__init__(parent, "切换校园账号" if switching else "登录校园账号", "graduation-cap")
        self.setFixedWidth(400)
        self.account = self.entry("学号或工号", "user")
        self.password = self.entry("统一身份认证密码", "lock-simple")
        self.password.setEchoMode(LineEdit.EchoMode.Password)
        self.password.setInputMethodHints(
            Qt.InputMethodHint.ImhHiddenText
            | Qt.InputMethodHint.ImhSensitiveData
            | Qt.InputMethodHint.ImhNoPredictiveText
        )

        store = credential_store_name()
        self.remember = QCheckBox("记住密码")
        self.remember.setEnabled(bool(store))
        self.remember.setChecked(remembered and bool(store))
        remember_hint = (
            f"账号和密码保存在{store}，过期后不会自动登录。"
            + ("取消勾选并登录成功后移除原凭据。" if remembered else "")
            if store
            else "此设备仅支持单次登录。"
        )
        self.remember.setToolTip(tip_text(remember_hint))
        row = QHBoxLayout()
        self.use_saved = None
        if remembered and not switching:
            self.other = QPushButton("切换账号", objectName="subtle")
            self.other.clicked.connect(lambda: self.set_manual(True))
            row.addWidget(self.other)
            self.back = QPushButton("返回", objectName="subtle")
            self.back.clicked.connect(lambda: self.set_manual(False))
            self.top.addWidget(self.back)
            self.use_saved = QPushButton("使用已保存账号登录", objectName="primary")
            self.use_saved.setToolTip(
                tip_text("仅本次登录使用已保存的密码。账号冻结期间请勿尝试登录。")
            )
            self.use_saved.clicked.connect(lambda: self.done(2))
        row.addWidget(self.remember)
        row.addStretch()
        cancel = QPushButton("取消")
        cancel.clicked.connect(self.reject)
        row.addWidget(cancel)
        if self.use_saved:
            row.addWidget(self.use_saved)
        self.submit = QPushButton("确认切换" if switching else "登录", objectName="primary")
        self.submit.clicked.connect(self.accept)
        row.addWidget(self.submit)
        self.body.addLayout(row)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account.textChanged.connect(self.validate)
        self.password.textChanged.connect(self.validate)
        self.validate()
        self.set_manual(self.use_saved is None)

    def set_manual(self, manual):
        for control in (self.account, self.password, self.remember, self.submit):
            control.setVisible(manual)
        if self.use_saved:
            self.other.setVisible(not manual)
            self.use_saved.setVisible(not manual)
            self.back.setVisible(manual)
        self.submit.setDefault(manual)
        if manual:
            self.account.setFocus()
        else:
            self.account.clear()
            self.password.clear()
        self.adjustSize()

    def entry(self, title, symbol):
        field = LineEdit()
        field.setPlaceholderText(title)
        field.setAccessibleName(title)
        field.addAction(icon(symbol, MUTED), LineEdit.ActionPosition.LeadingPosition)
        field.setMaxLength(256)
        field.setMinimumHeight(38)
        self.body.addWidget(field)
        return field

    def validate(self):
        self.submit.setEnabled(bool(self.account.text().strip() and self.password.text()))

    def ask(self) -> Credentials | SavedLogin | None:
        try:
            result = self.exec()
            if result == 2 and self.use_saved:
                return SavedLogin.USE
            if result == QDialog.DialogCode.Accepted and self.submit.isEnabled():
                return Credentials(
                    self.account.text().strip(), self.password.text(), self.remember.isChecked()
                )
            return None
        finally:
            self.password.clear()
            self.account.clear()
            self.deleteLater()


class VerificationDialog(Panel):
    def __init__(self, parent, image: bytes):
        super().__init__(parent, "输入学校验证码", "shield-check")
        self.info("请按下图输入验证码。取消后会停止本次登录。")
        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        picture = QPixmap()
        picture.loadFromData(image)
        preview.setPixmap(picture)
        self.body.addWidget(preview)
        self.code = LineEdit()
        self.code.setPlaceholderText("验证码")
        self.code.setMaxLength(16)
        self.body.addWidget(self.code)
        self.buttons("继续登录")
        self.findChild(QPushButton, "primary").setDefault(True)


class CampusAccountController(QObject):
    """管理全局账号操作。工作线程只发送结果和验证码，所有弹窗都在主线程。"""

    completed = Signal(object)
    challenge = Signal(object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.auth = window.service.auth
        self.job = None
        self.completed.connect(self.finish, Qt.ConnectionType.QueuedConnection)
        self.challenge.connect(self.verify, Qt.ConnectionType.QueuedConnection)
        self.message = QLabel(objectName="accountStatus")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        self.message.hide()
        self.timeout = QTimer(self, singleShot=True)
        self.timeout.timeout.connect(self.message.hide)

    def menu(self, control):
        menu = Menu(control)
        fill_account_menu(menu, self.auth, self.run)
        menu.exec(control.mapToGlobal(control.rect().bottomLeft()))
        menu.deleteLater()

    def notify(self, text, *, pending=False):
        self.timeout.stop()
        self.message.setText(text)
        self.message.show()
        if not pending:
            self.timeout.start(5000)

    def run(self, action):
        if self.job or self.window.closing:
            return
        try:
            state = self.auth.account_status()
        except StorageError as exc:
            self.notify(str(exc))
            return
        if state.busy:
            self.notify("校园服务正在处理请求，请稍后再试。")
            return
        if action in ("login", "switch"):
            credentials = LoginDialog(
                self.window, remembered=state.remembered, switching=action == "switch"
            ).ask()
            if not credentials:
                return
            self.system = (
                CampusSystem.SPORTS if self.window.sports.isVisible() else CampusSystem.NOTICES
            )
            job = self.auth.sign_in(self.system, credentials, challenge=self.challenge.emit)
        elif action in ("logout", "forget"):
            if (
                action == "forget"
                and QMessageBox.question(
                    self.window,
                    "退出并忘记账号",
                    "退出所有校园服务，并删除本机保存的账号和密码？本地资料将保留。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            job = self.auth.sign_out(forget=action == "forget")
        else:
            return
        if job is None:
            self.notify("校园服务正在处理请求，请稍后再试。")
            return
        self.action = action
        self.job = job
        self.window.notices.restore_timer.stop()
        if self.window.payment_window:
            self.window.payment_window.reject()
        self.notify(
            "正在验证校园账号…" if action in ("login", "switch") else "正在退出…", pending=True
        )
        job.add_done_callback(self.completed.emit)

    def verify(self, event):
        if not self.job or self.window.closing:
            self.auth.respond(event, None)
            return
        dialog = VerificationDialog(self.window, event.image)
        result = dialog.exec()
        self.auth.respond(
            event, dialog.code.text().strip() if result == QDialog.DialogCode.Accepted else None
        )
        dialog.deleteLater()

    def finish(self, job):
        if job is not self.job:
            return
        self.job = None
        if self.window.closing:
            return
        try:
            job.result()
        except (CampusAuthError, StorageError) as exc:
            self.notify(str(exc))
            return
        except Exception:
            self.notify("未能完成账号操作，请检查校园账号状态。")
            return
        self.window.booking_alert.hide()
        self.window.booking_poll = None
        self.window.notices.update_schedule()
        if self.action in ("login", "switch"):
            if self.system == CampusSystem.SPORTS and self.window.sports.isVisible():
                self.window.sports.refresh_after_login()
            elif self.window.notices.isVisible():
                self.window.notices.reload(keep_position=True)
        self.notify(
            {
                "login": "已登录校园账号",
                "switch": "已切换校园账号",
                "logout": "已退出校园账号",
                "forget": "已退出并清除本机登录信息",
            }[self.action]
        )
