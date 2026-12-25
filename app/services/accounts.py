"""按本机用户和认证系统隔离凭据。数据库只保存指向系统凭据库的随机编号。"""

import json
import sys
from uuid import uuid4

from app.campus.identity import CampusAuthError, CampusSystem, Credentials, Realm, SiteSession
from app.db.models import CampusIdentity


def credential_store_name():
    return {"darwin": "macOS 钥匙串", "win32": "Windows 凭据管理器"}.get(sys.platform)


# CAS 保留旧键名以复用已经保存的系统条目，升级时不需要读取或复制密码。
_SERVICES = {
    Realm.CAS: "Personal Campus Agent · 深圳大学公文通",
    Realm.LIBRARY: "Personal Campus Agent · 深圳大学图书馆",
}


def _keychain():
    if sys.platform == "darwin":
        from keyring.backends.macOS import Keyring

        return Keyring()
    if sys.platform == "win32":
        from keyring.backends.Windows import WinVaultKeyring

        return WinVaultKeyring()
    raise CampusAuthError("此设备只支持单次登录。")


class CredentialStore:
    def __init__(self, sessions, owner):
        self._sessions = sessions
        self._owner = owner

    def _key(self, realm: Realm) -> str | None:
        with self._sessions() as db:
            row = db.get(CampusIdentity, (self._owner, realm.value))
            return row.login_ref if row else None

    def remembered(self, realm: Realm) -> bool:
        return bool(self._key(realm))

    def load(self, realm: Realm) -> Credentials:
        key = self._key(realm)
        if not key:
            raise CampusAuthError("没有保存的校园账号，请先登录。")
        try:
            raw = _keychain().get_password(_SERVICES[realm], key)
            pair = json.loads(raw) if raw else None
            if (
                isinstance(pair, list)
                and len(pair) == 2
                and all(isinstance(s, str) and s for s in pair)
            ):
                return Credentials(*pair, remember=True)
        except Exception:
            # 系统异常可能包含凭据或文件路径。
            raise CampusAuthError("无法读取系统凭据，请重新登录。") from None
        raise CampusAuthError("已保存的登录信息不可用，请重新登录。")

    @staticmethod
    def _site(system):
        return f"Personal Campus Agent · session · {system.value}"

    def session(self, system: CampusSystem) -> SiteSession | None:
        key = self._key(system.realm)
        if not key:
            return None
        try:
            raw = _keychain().get_password(self._site(system), key)
            if not raw:
                return None
            account, cookies = json.loads(raw)
            if not isinstance(account, str) or not account or not isinstance(cookies, list):
                return None
            if cookies and all(isinstance(c, dict) for c in cookies):
                return SiteSession(account, tuple(cookies))
        except Exception:
            # 系统凭据库不可用时也不自动读取密码。
            return None
        return None

    def save_session(self, system: CampusSystem, session: SiteSession):
        key = self._key(system.realm)
        if not key or not session.cookies:
            return
        try:
            data = json.dumps([session.account, session.cookies], separators=(",", ":"))
            _keychain().set_password(self._site(system), key, data)
        except Exception:
            raise CampusAuthError("本次会话仅在运行期间有效，未能保存到系统凭据库。") from None

    def clear_session(self, system: CampusSystem):
        key = self._key(system.realm)
        if key:
            try:
                store = _keychain()
                if store.get_password(self._site(system), key) is not None:
                    store.delete_password(self._site(system), key)
            except Exception:
                raise CampusAuthError("无法清除已保存的校园会话，请检查系统凭据库。") from None

    def clear_sessions(self, realm: Realm):
        """同时清理本次启动还没有打开过的站点。某项失败时仍尝试清理其他站点。"""
        failed = False
        for system in CampusSystem:
            if system.realm == realm:
                try:
                    self.clear_session(system)
                except CampusAuthError:
                    failed = True
        if failed:
            raise CampusAuthError("部分校园会话未能清除，请检查系统凭据库后重试。")

    def save_verified(self, realm: Realm, login: Credentials):
        """只能在目标服务确认使用了输入的凭据后调用。"""
        if not login.remember:
            self.forget(realm)
            return
        try:
            previous = self._key(realm)
            key = previous or uuid4().hex
            store = _keychain()
            if previous and self.load(realm).account != login.account:
                self.clear_sessions(realm)
            store.set_password(_SERVICES[realm], key, json.dumps([login.account, login.password]))
            if not previous:
                try:
                    with self._sessions.begin() as db:
                        db.add(
                            CampusIdentity(owner_id=self._owner, realm=realm.value, login_ref=key)
                        )
                except Exception:
                    store.delete_password(_SERVICES[realm], key)
                    raise
        except Exception:
            store_name = credential_store_name() or "系统凭据"
            raise CampusAuthError(
                f"本次已登录，但未能更新{store_name}。请检查访问权限，原登录信息可能仍在。"
            ) from None

    def forget(self, realm: Realm):
        try:
            key = self._key(realm)
            if not key:
                return
            store = _keychain()
            self.clear_sessions(realm)
            if store.get_password(_SERVICES[realm], key) is not None:
                store.delete_password(_SERVICES[realm], key)
            with self._sessions.begin() as db:
                row = db.get(CampusIdentity, (self._owner, realm.value))
                if row and row.login_ref == key:
                    db.delete(row)
        except Exception:
            raise CampusAuthError("未能清除登录信息，请检查系统凭据访问权限后重试。") from None
