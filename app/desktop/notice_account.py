"""公文通登录表单与验证码输入。"""

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton

from app.desktop.dialogs import Panel
from app.desktop.theme import MUTED, icon, label
from app.services.accounts import Credentials, credential_store_name


class LoginDialog(Panel):
    def __init__(self, parent, *, remembered=False):
        super().__init__(parent, "登录深大公文通", "graduation-cap")
        self.setFixedWidth(420)
        self.info(
            "收起侧栏后，聊天仍可使用本次登录。退出应用或选择「结束后台会话」即可断开。账号和密码不会发送给模型。"
        )
        self.account = self.entry("学号或工号", "user")
        self.password = self.entry("统一身份认证密码", "lock-simple")
        self.password.setEchoMode(QLineEdit.EchoMode.Password)
        self.password.setInputMethodHints(
            Qt.InputMethodHint.ImhHiddenText
            | Qt.InputMethodHint.ImhSensitiveData
            | Qt.InputMethodHint.ImhNoPredictiveText
        )
        store = credential_store_name()
        supported = bool(store)
        hint = (
            f"验证成功后保存在{store}中，下次同步自动登录。"
            if supported
            else "此设备仅支持单次登录。"
        )
        self.remember = self.setting("记住账号和密码", hint, remembered and supported)
        self.remember.setEnabled(supported)
        if remembered:
            self.info("取消勾选并成功登录后会移除已保存的凭据。原有本地公文仍会保留。")
        self.buttons("登录并同步")
        self.submit = self.findChild(QPushButton, "primary")
        self.submit.setDefault(True)
        self.account.textChanged.connect(self.validate)
        self.password.textChanged.connect(self.validate)
        self.validate()

    def entry(self, title, symbol):
        self.body.addWidget(label(title, 13, bold=True))
        field = QLineEdit()
        field.setPlaceholderText(f"请输入{title}")
        field.setAccessibleName(title)
        field.addAction(icon(symbol, MUTED), QLineEdit.ActionPosition.LeadingPosition)
        field.setMaxLength(256)
        field.setMinimumHeight(36)
        self.body.addWidget(field)
        return field

    def validate(self):
        self.submit.setEnabled(bool(self.account.text().strip() and self.password.text()))

    def ask(self) -> Credentials | None:
        try:
            if self.exec() == QDialog.DialogCode.Accepted and self.submit.isEnabled():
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
        self.code = QLineEdit()
        self.code.setPlaceholderText("验证码")
        self.code.setMaxLength(16)
        self.body.addWidget(self.code)
        self.buttons("继续登录")
        self.findChild(QPushButton, "primary").setDefault(True)
