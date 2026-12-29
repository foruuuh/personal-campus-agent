"""按本机设备和认证系统隔离凭据。SQLite 仅保存随机索引和非敏感的绑定信息。"""

import json
import sys
from contextlib import ExitStack
from threading import RLock
from uuid import uuid4

from app.campus.identity import CampusAuthError, CampusSystem, Credentials, Realm, SiteSession
from app.db.models import CampusIdentity, CampusSessionRef
from app.services.workspaces import account_digest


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
    """每台设备、每个认证系统各一个密码槽和会话槽。仅主动操作能读密码。"""

    def __init__(self, sessions, owner):
        self._sessions = sessions
        self._owner = owner
        self._lock = RLock()

    def _key(self, realm: Realm) -> str | None:
        with self._sessions() as db:
            row = db.get(CampusIdentity, (self._owner, realm.value))
            return row.login_ref if row else None

    def _slot(self, realm: Realm) -> CampusSessionRef | None:
        with self._sessions() as db:
            return db.get(CampusSessionRef, (self._owner, realm.value))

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
                slot = self._slot(realm)
                if slot and slot.account_key and not self._matches(slot, pair[0]):
                    raise ValueError
                return Credentials(*pair, remember=True, keep_session=None if slot else False)
        except Exception:
            # 系统异常可能包含凭据或文件路径。
            raise CampusAuthError("无法读取系统凭据，请重新登录。") from None
        raise CampusAuthError("已保存的登录信息不可用，请重新登录。")

    @staticmethod
    def _site(name: str) -> str:
        return f"Personal Campus Agent · session · {name}"

    @staticmethod
    def _matches(slot: CampusSessionRef, account: str) -> bool:
        return slot.account_key == account_digest(slot.session_ref, account)

    def legacy_session(self, realm: Realm = Realm.CAS) -> bool:
        """旧版只有密码槽编号，没有站点索引。仅允许用户显式尝试恢复。"""
        slot = self._slot(realm)
        return bool(slot and slot.active and slot.account_key is None and slot.sites)

    def bind_legacy(self, realm: Realm, account: str):
        """只在校方已核验旧会话的身份后补齐索引。"""
        with self._lock, self._sessions.begin() as db:
            slot = db.get(CampusSessionRef, (self._owner, realm.value))
            if (
                not slot
                or not slot.active
                or (slot.account_key and not self._matches(slot, account))
            ):
                raise CampusAuthError("本机校园会话已变更。")
            slot.account_key = account_digest(slot.session_ref, account)

    def _present(self, realm: Realm, name: str) -> bool:
        slot = self._slot(realm)
        return bool(slot and slot.active and name in slot.sites)

    def has_session(self, system: CampusSystem) -> bool:
        return self._present(system.realm, system.value)

    def has_sso(self) -> bool:
        return self._present(Realm.CAS, "sso")

    def session(self, system: CampusSystem) -> SiteSession | None:
        return self._read(system.realm, system.value)

    def sso(self) -> SiteSession | None:
        return self._read(Realm.CAS, "sso")

    def save_session(self, system: CampusSystem, session: SiteSession):
        self._save(system.realm, system.value, session)

    def save_sso(self, session: SiteSession):
        self._save(Realm.CAS, "sso", session)

    def clear_session(self, system: CampusSystem):
        self._clear(system.realm, system.value)

    def clear_sso(self):
        self._clear(Realm.CAS, "sso")

    def _read(self, realm: Realm, name: str) -> SiteSession | None:
        with self._lock:
            slot = self._slot(realm)
            if not slot or not slot.active or name not in slot.sites:
                return None
            try:
                raw = _keychain().get_password(self._site(name), slot.session_ref)
            except Exception:
                # 临时不可读不能当作会话失效，否则上层会错误地要求输入密码。
                raise CampusAuthError("暂时无法读取系统凭据库，已保留会话，请稍后重试。") from None
            if raw is None:
                self._mark(slot, name, False)
                return None
            try:
                account, cookies = json.loads(raw)
                if (
                    isinstance(account, str)
                    and account.strip()
                    and (slot.account_key is None or self._matches(slot, account))
                    and isinstance(cookies, list)
                    and cookies
                    and all(isinstance(c, dict) for c in cookies)
                ):
                    return SiteSession(account, tuple(cookies))
            except (ValueError, TypeError, RecursionError):
                pass
            # 损坏或串号的票据不再参与下次恢复，其他站点保持原状。
            self._clear(realm, name)
            return None

    def _mark(self, slot: CampusSessionRef, name: str, present: bool):
        if (name in slot.sites) == present:
            return
        with self._sessions.begin() as db:
            row = db.get(CampusSessionRef, (slot.owner_id, slot.realm))
            if row and row.session_ref == slot.session_ref:
                sites = set(row.sites)
                if present:
                    sites.add(name)
                else:
                    sites.discard(name)
                row.sites = sorted(sites)

    def _save(self, realm: Realm, name: str, session: SiteSession):
        with self._lock:
            slot = self._slot(realm)
            if not slot or not slot.active or not session.cookies:
                return
            if not self._matches(slot, session.account):
                raise CampusAuthError("校园身份已变更，未保存旧会话。")
            try:
                data = json.dumps([session.account, session.cookies], separators=(",", ":"))
                _keychain().set_password(self._site(name), slot.session_ref, data)
                try:
                    self._mark(slot, name, True)
                except Exception:
                    # 第一次写会话索引失败，回收未被数据库引用的票据。
                    self._remove(self._site(name), slot.session_ref)
                    raise
            except Exception:
                raise CampusAuthError("本次会话仅在运行期间有效，未能保存到系统凭据库。") from None

    @staticmethod
    def _remove(service: str, key: str):
        store = _keychain()
        if store.get_password(service, key) is not None:
            store.delete_password(service, key)

    def _clear(self, realm: Realm, name: str):
        with self._lock:
            slot = self._slot(realm)
            if not slot or name not in slot.sites:
                return
            try:
                self._remove(self._site(name), slot.session_ref)
                self._mark(slot, name, False)
            except Exception:
                raise CampusAuthError("无法清除已保存的校园会话，请检查系统凭据库。") from None

    def clear_sessions(self, realm: Realm):
        """先在本机禁止恢复，再逐项清除（含 SSO）。清除失败仍保留索引以便重试。"""
        with self._lock:
            with self._sessions.begin() as db:
                slot = db.get(CampusSessionRef, (self._owner, realm.value))
                if not slot:
                    return
                slot.active = False
                sites = list(slot.sites)
            failed = False
            for name in sites:
                try:
                    self._clear(realm, name)
                except CampusAuthError:
                    failed = True
            if failed:
                raise CampusAuthError("部分校园会话未能清除，请检查系统凭据库后重试。")

    def _publish(self, realm, login, *, previous, key, reusable):
        """密码引用和会话绑定一起提交，已有同账号的站点会话可以继续使用。"""
        with self._sessions.begin() as db:
            ref = (self._owner, realm.value)
            entry = db.get(CampusIdentity, ref)
            if key:
                if not entry:
                    entry = CampusIdentity(owner_id=self._owner, realm=realm.value)
                    db.add(entry)
                entry.login_ref = key
            elif entry:
                db.delete(entry)

            slot = db.get(CampusSessionRef, ref)
            if login.persistent:
                if not slot:
                    slot = CampusSessionRef(owner_id=self._owner, realm=realm.value)
                    db.add(slot)
                if not reusable:
                    slot.session_ref = uuid4().hex
                    slot.sites = []
                slot.active = True
                slot.account_key = account_digest(slot.session_ref, login.account)
            elif slot:
                db.delete(slot)

            if previous and previous != key:
                db.flush()
                self._remove(_SERVICES[realm], previous)

    def save_verified(self, realm: Realm, login: Credentials, *, saved: bool = False):
        """只允许校方验证成功后调用。复用已保存的密码不会再次读取或写入密码。"""
        if not login.remember and not login.persistent:
            self.forget(realm)
            return
        try:
            with self._lock, ExitStack() as rollback:
                previous = self._key(realm)
                slot = self._slot(realm)
                if saved and not previous:
                    raise ValueError
                key = previous if saved else None
                if login.remember and not saved:
                    # 先确认新凭据可写，避免权限被拒时提前清空原账号会话。
                    key = uuid4().hex
                    _keychain().set_password(
                        _SERVICES[realm], key, json.dumps([login.account, login.password])
                    )
                    rollback.callback(self._remove, _SERVICES[realm], key)
                reusable = (
                    login.persistent
                    and slot is not None
                    and slot.active
                    and (self._matches(slot, login.account) or (saved and not slot.account_key))
                )
                if slot and not reusable:
                    self.clear_sessions(realm)
                self._publish(realm, login, previous=previous, key=key, reusable=reusable)
                rollback.pop_all()
        except Exception:
            raise CampusAuthError(
                "本次已登录，但未能更新已保存的登录信息。请检查访问权限，原登录信息可能仍在。"
            ) from None

    def forget(self, realm: Realm):
        with self._lock:
            try:
                self.clear_sessions(realm)
                key = self._key(realm)
                if key:
                    self._remove(_SERVICES[realm], key)
                with self._sessions.begin() as db:
                    for model in (CampusIdentity, CampusSessionRef):
                        row = db.get(model, (self._owner, realm.value))
                        if row:
                            db.delete(row)
            except Exception:
                raise CampusAuthError("未能清除登录信息，请检查系统凭据访问权限后重试。") from None
