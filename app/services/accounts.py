"""只使用操作系统提供的凭据存储。SQLite 只保存随机引用。"""

import json
import sys
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu import BoardError, NoticeInbox
from app.campus.szu.auth import Credentials


def credential_store_name():
    return {"darwin": "macOS 钥匙串", "win32": "Windows 凭据管理器"}.get(sys.platform)


SERVICE = "Personal Campus Agent · 深圳大学公文通"


def _keychain():
    # 指定系统后端，禁用可配置的文件后端与明文降级。
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        return Keyring()
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring()
    raise BoardError("此设备只支持单次登录。")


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
                raise BoardError("无法读取系统凭据，请在公文通中重新登录。") from None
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
            store_name = credential_store_name() or "系统凭据"
            raise BoardError(f"已登录，但未能更新{store_name}。请检查访问权限。") from None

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
            raise BoardError("未能清除登录信息，请检查系统凭据访问权限后重试。") from None
