"""一个本机用户一个认证服务。各业务系统独立持有会话，认证信息不进入 Agent。"""

from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from dataclasses import dataclass
from threading import Lock, RLock

from app.campus.identity import (
    AuthState,
    CampusAuthError,
    CampusSystem,
    Credentials,
    Realm,
    SavedLogin,
    SessionExpired as SessionExpired,
    SiteOffline as SiteOffline,
    SiteSession,
)
from app.services.accounts import CredentialStore
from app.services.auth_session import AuthEvent, AuthKind, AuthSession, LoginClient, Pause
from app.services.records import storage

# 账号中心复用办事大厅的已登录身份页，核对其业务编号与登录名的绑定。
# 不读取预约或场次，公文通的列表也不参与账号中心登录判定。
ACCOUNT_ENTRY = CampusSystem.SPORTS


@dataclass(frozen=True, slots=True)
class AuthStatus:
    connected: bool
    remembered: bool
    busy: bool
    paused: bool
    state: AuthState = AuthState.GUEST
    label: str = ""
    persistent: bool = False
    recoverable: bool = False
    waiting_for_sso: bool = False
    disconnected: tuple[CampusSystem, ...] = ()


class CampusAuthService:
    def __init__(self, sessions, owner, *, workspaces=None, on_change=None, idle=None):
        self._store = CredentialStore(sessions, owner)
        self._lock = RLock()
        self._channels: dict[CampusSystem, AuthSession] = {}
        self._cleanup = ThreadPoolExecutor(max_workers=1, thread_name_prefix="campus-sign-out")
        self._closed = False
        self._spaces = workspaces
        self._change = on_change
        self._idle = idle
        self._owner = workspaces.current() if workspaces else owner
        self._label = workspaces.label(self._owner) if workspaces else ""
        self._persistent = bool(self._label)
        self._sso: SiteSession | None = None
        self._sso_lock = Lock()
        self._sso_paused = False
        self._exiting = False

    @property
    def changing(self):
        return self._exiting or any(c._changing and c.busy for c in self._channels.values())

    def _activate(self, account, persist, *, owner=None):
        if self._spaces:
            if owner is None:
                owner = self._spaces.owner_for(account)
            self._spaces.activate(owner, persist=persist)
            self._owner = owner
            self._label = self._spaces.label(owner)
            self._change(owner)
        self._persistent = persist

    @property
    def legacy_pending(self):
        return bool(self._label and self._spaces.legacy_pending(self._owner))

    @storage
    def resolve_legacy(self, *, accept):
        with self._lock:
            if (
                any(c.busy or c.stopping for c in self._channels.values())
                or not self.legacy_pending
                or (self._idle and not self._idle())
            ):
                raise CampusAuthError("无法变更当前工作区。")
            self._owner = self._spaces.resolve_legacy(self._owner, accept=accept)
            self._change(self._owner)

    def register[C: LoginClient](
        self,
        system: CampusSystem,
        factory: Callable[[Callable[[], bool]], AbstractContextManager[C]],
        *,
        recoverable: tuple[type[Exception], ...] = (),
    ) -> "AuthSession[C]":
        """注册受信任的客户端。注册本身不发起网络请求。"""
        with self._lock:
            if self._closed or system in self._channels:
                raise RuntimeError("认证服务已关闭或该系统已注册。")
            channel = AuthSession(self, system, factory, recoverable)
            self._channels[system] = channel
            return channel

    def channel(self, system, factory, *, recoverable=()):
        """工作区切换只重新绑定业务数据，保留刚刚验证过的连接及其工作线程。"""
        with self._lock:
            return self._channels.get(system) or self.register(
                system, factory, recoverable=recoverable
            )

    @storage
    def status(self, system: CampusSystem) -> AuthStatus:
        with self._lock:
            return self._status((self._channels[system],), system.realm)

    def _status(self, group, realm, *, overall=False):
        cas = realm == Realm.CAS
        label = self._label if cas else ""
        active = {c.system for c in group if c.ready and c._authenticated}
        connected = bool(active)
        recoverable = any(c.recoverable for c in group)
        if self._exiting:
            state = AuthState.SIGNING_OUT
        elif any(c._challenge for c in group):
            state = AuthState.VERIFYING
        elif any(c._restoring for c in group):
            state = AuthState.RESTORING
        elif any(c._changing and c.busy for c in group):
            state = AuthState.SIGNING_IN
        elif connected:
            state = AuthState.CONNECTED
        elif any(c.paused and c.recoverable for c in group):
            state = AuthState.OFFLINE
        elif recoverable:
            state = AuthState.SAVED
        elif label and (overall or any(c._pause == Pause.SIGN_IN for c in group)):
            state = AuthState.EXPIRED
        else:
            state = AuthState.GUEST
        return AuthStatus(
            connected,
            self._store.remembered(realm),
            any(c.busy or c.stopping for c in group),
            all(c.paused for c in group),
            state,
            label,
            cas
            and self._persistent
            and (self._store.has_sso() or any(self._store.has_session(c.system) for c in group)),
            recoverable,
            any(c._pause == Pause.WAIT_SSO and c.paused and c.recoverable for c in group),
            tuple(c.system for c in group if c.system not in active),
        )

    def _group(self, realm):
        return tuple(c for c in self._channels.values() if c.system.realm == realm)

    @storage
    def account_status(self, realm: Realm = Realm.CAS) -> AuthStatus:
        """只读本地状态，不打开校方页面或读取密码。"""
        with self._lock:
            return self._status(self._group(realm), realm, overall=True)

    def connect(self, system: CampusSystem, *, challenge=None):
        """只恢复会话。即使用户保存过密码，也绝不走表单。"""
        channel = self._channels[system]
        legacy = bool(self._spaces and not self._label and system.realm == Realm.CAS)
        return channel._submit(channel._resume, legacy, challenge, changing=legacy)

    @storage
    def ensure_services(self, owner: int, *, retry_offline=False):
        """桌面就绪后只恢复本站会话或共享票据。不会读密码或启动业务同步。"""
        with self._lock:
            if (
                self._closed
                or self.changing
                or owner != self._owner
                or not self._label
                or self.legacy_pending
            ):
                return {}
            jobs = {}
            for system in (CampusSystem.NOTICES, CampusSystem.SPORTS):
                channel = self._channels.get(system)
                if (
                    channel
                    and (job := channel.connect_background(retry_offline=retry_offline)) is not None
                ):
                    jobs[system] = job
            return jobs

    def sign_in(
        self,
        system: CampusSystem,
        credentials: Credentials | SavedLogin,
        *,
        challenge=None,
        keep_session: bool | None = None,
    ):
        """显式登录只验证一个站点，不触发同步、场馆查询或其他站点的密码提交。"""
        channel = self._channels[system]
        return channel._submit(
            channel._sign_in, credentials, challenge, keep_session, changing=True
        )

    def respond(self, event: AuthEvent, code: str | bool | None):
        return self._channels[event.system].respond(event.request_id, code)

    def sign_out(self, *, forget=False, realm: Realm = Realm.CAS):
        """先封住同一身份的请求入口，再由各站点原工作线程释放客户端。"""
        with self._lock:
            group = self._group(realm)
            if (
                self._closed
                or self._exiting
                or not group
                or (self._idle and not self._idle())
                or any(c.busy or c.stopping or c._closed for c in group)
            ):
                return None
            self._exiting = True
            for channel in group:
                channel.stopping = True
                channel._pause = Pause.SIGN_IN
                channel._stop.set()
            jobs = [c._pool.submit(c._disconnect) for c in group]
            return self._cleanup.submit(self._finish_sign_out, group, jobs, realm, forget)

    def _finish_sign_out(self, group, jobs, realm, forget):
        try:
            failures = [job.exception() for job in jobs]
            if realm == Realm.CAS:
                self._sso = None
                self._sso_paused = False
                self._persistent = False
                if self._spaces:
                    self._spaces.logout()
                    self._owner = self._spaces.guest()
                    self._label = ""
                    self._change(self._owner)
            if forget:
                self._store.forget(realm)
            else:
                self._store.clear_sessions(realm)
            if any(failures):
                raise CampusAuthError("校园会话未完全关闭，请重启应用。")
        finally:
            with self._lock:
                self._exiting = False
                for channel in group:
                    channel.stopping = False
            for channel in group:
                channel._emit(AuthKind.STOPPED)

    def _siblings(self, system):
        return [
            other
            for name, other in self._channels.items()
            if name != system and name.realm == system.realm
        ]

    def close(self):
        with self._lock:
            if self._closed:
                return
            self._closed = True
            channels = tuple(self._channels.values())
        self._cleanup.shutdown(wait=True)
        for channel in channels:
            channel.close()
        self._sso = None
