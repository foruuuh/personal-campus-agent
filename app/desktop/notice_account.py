"""公文通的账号与登录 UI。仅工作线程读写 macOS 钥匙串。"""

import json
import sys
from uuid import uuid4

from PySide6.QtCore import Qt
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import QDialog, QLabel, QLineEdit, QPushButton
from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu import BoardError, NoticeInbox
from app.campus.szu.auth import Credentials
from app.desktop.dialogs import Panel
from app.desktop.theme import MUTED, icon, label

SERVICE = "Personal Campus Agent · 深圳大学公文通"


def _keychain():
    # 指定系统后端，禁用可配置的文件后端与明文降级。
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        return Keyring()
    raise BoardError("此设备不支持 macOS 钥匙串，请使用单次登录。")


class LoginStore:
    def __init__(self, inbox: NoticeInbox):
        self.inbox = inbox

    def load(self) -> Credentials:
        key = self.inbox.options().login_ref
        if key:
            try:
                raw = _keychain().get_password(SERVICE, key)
                if raw:
                    pair = json.loads(raw)
                    if (
                        isinstance(pair, list)
                        and len(pair) == 2
                        and all(isinstance(s, str) and s for s in pair)
                    ):
                        return Credentials(*pair, remember=True)
            except Exception:  # noqa: BLE001 - 不转发后端异常及任何凭据
                raise BoardError("无法读取钥匙串，请在公文通中重新登录。") from None
        raise BoardError("没有保存的登录信息，请在公文通中登录。")

    def save(self, login: Credentials):
        if not login.remember:
            self.forget()
            return
        previous = self.inbox.options().login_ref
        key = previous or uuid4().hex
        try:
            store = _keychain()
            store.set_password(SERVICE, key, json.dumps([login.account, login.password]))
            if not previous:
                try:
                    self.inbox.set_login_ref(key)
                except SQLAlchemyError:
                    store.delete_password(SERVICE, key)
                    raise
        except Exception:  # noqa: BLE001
            raise BoardError("已登录，但未能更新钥匙串。请检查系统钥匙串权限。") from None

    def forget(self):
        key = self.inbox.options().login_ref
        if not key:
            return
        try:
            store = _keychain()
            if store.get_password(SERVICE, key) is not None:
                store.delete_password(SERVICE, key)
            self.inbox.set_login_ref(None)
        except Exception:  # noqa: BLE001
            raise BoardError("未能清除登录信息，请检查钥匙串权限后重试。") from None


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
        supported = sys.platform == "darwin"
        hint = (
            "验证成功后保存在这台 Mac 的钥匙串中，下次同步自动登录。"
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
