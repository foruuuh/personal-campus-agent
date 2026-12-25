"""一个本机用户一个认证服务。各业务系统独立持有会话，认证信息不进入 Agent。"""

from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event, RLock
from typing import Protocol
from uuid import uuid4

from app.campus.identity import (
    CampusAuthError,
    CampusSystem,
    Credentials,
    Realm,
    SavedLogin,
    SessionExpired,
    SiteSession,
)
from app.services.accounts import CredentialStore
from app.services.records import storage


class LoginClient(Protocol):
    def login(
        self,
        *,
        credentials: Credentials,
        captcha: Callable[[bytes], str | None] | None,
        timeout: int,
    ) -> bool:
        """已进入目标系统后返回是否使用了指定凭据，认证失败必须抛出异常。"""
        ...

    def session_cookies(self) -> tuple[dict, ...]: ...

    def restore(self, session: SiteSession) -> None: ...


class _Pause(StrEnum):
    STOPPED = "stopped"  # 暂停后台恢复。
    SIGN_IN = "sign_in"  # 认证失败或凭据不再适用，下次请用户重新登录。


class AuthKind(StrEnum):
    STARTED = "started"
    CONNECTING = "connecting"
    VERIFY = "verify"
    ACCOUNT = "account"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class AuthEvent:
    system: CampusSystem
    kind: AuthKind
    interactive: bool = False
    request_id: str = ""
    image: bytes = field(default=b"", repr=False)
    remembered: bool = False
    warning: str = ""


@dataclass(frozen=True, slots=True)
class AuthStatus:
    connected: bool
    remembered: bool
    busy: bool
    paused: bool


class CampusAuthService:
    def __init__(self, sessions, owner):
        self._store = CredentialStore(sessions, owner)
        self._lock = RLock()
        self._channels: dict[CampusSystem, AuthSession] = {}
        self._cleanup = ThreadPoolExecutor(max_workers=1, thread_name_prefix="campus-sign-out")
        self._closed = False

    def register[C: LoginClient](
        self,
        system: CampusSystem,
        factory: Callable[[Callable[[], bool]], AbstractContextManager[C]],
        *,
        recoverable: tuple[type[Exception], ...] = (),
    ) -> "AuthSession[C]":
        """只在应用组装时注册受信任的校方客户端。按需登录，不预先连接其他系统。"""
        with self._lock:
            if self._closed or system in self._channels:
                raise RuntimeError("认证服务已关闭或该系统已注册。")
            channel = AuthSession(self, system, factory, recoverable)
            self._channels[system] = channel
            return channel

    @storage
    def status(self, system: CampusSystem) -> AuthStatus:
        channel = self._channels[system]
        return AuthStatus(channel.ready, channel.remembered, channel.busy, channel.paused)

    def _group(self, realm):
        return tuple(c for c in self._channels.values() if c.system.realm == realm)

    @storage
    def account_status(self, realm: Realm = Realm.CAS) -> AuthStatus:
        """只读本地状态，不打开校方页面或读取密码。"""
        with self._lock:
            group = self._group(realm)
            return AuthStatus(
                any(c.ready for c in group),
                self._store.remembered(realm),
                any(c.busy or c.stopping for c in group),
                all(c.paused for c in group),
            )

    def sign_in(
        self, system: CampusSystem, credentials: Credentials | SavedLogin, *, challenge=None
    ):
        """显式登录只验证一个站点，不触发同步、场馆查询或其他站点的密码提交。"""
        channel = self._channels[system]
        return channel._submit(channel._sign_in, credentials, challenge, changing=True)

    def respond(self, event: AuthEvent, code: str | None):
        return self._channels[event.system].respond(event.request_id, code)

    def sign_out(self, *, forget=False, realm: Realm = Realm.CAS):
        """先封住同一身份的请求入口，再由各站点原工作线程释放客户端。"""
        with self._lock:
            group = self._group(realm)
            if self._closed or not group or any(c.busy or c.stopping or c._closed for c in group):
                return None
            for channel in group:
                channel.stopping = True
                channel._pause = _Pause.SIGN_IN
                channel._stop.set()
            jobs = [c._pool.submit(c._disconnect) for c in group]
            return self._cleanup.submit(self._finish_sign_out, group, jobs, realm, forget)

    def _finish_sign_out(self, group, jobs, realm, forget):
        try:
            failures = [job.exception() for job in jobs]
            if forget:
                self._store.forget(realm)
            else:
                self._store.clear_sessions(realm)
            if any(failures):
                raise CampusAuthError("校园会话未完全关闭，请重启应用。")
        finally:
            with self._lock:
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


class AuthSession[C: LoginClient]:
    """浏览器与请求始终在同一工作线程运行。普通请求只能复用业务会话，绝不提交密码。"""

    def __init__(self, auth: CampusAuthService, system: CampusSystem, factory, recoverable):
        self._auth = auth
        self.system = system
        self._factory = factory
        self._recoverable = recoverable
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"szu-{system.value}")
        self._future: Future | None = None
        self._stack = ExitStack()
        self._client: C | None = None
        self._saved: SiteSession | None = None
        self._authenticated = False
        self._changing = False
        self._closed = False
        self._stop = Event()
        self._verified = Event()
        self._challenge = self._code = None
        self.stopping = False
        self._pause: _Pause | None = None
        self.listener: Callable[[AuthEvent], None] | None = None

    @property
    def paused(self) -> bool:
        return self._pause is not None

    def needs_credentials(self, remembered: bool) -> bool:
        return not self.ready and (
            not remembered
            or self._pause == _Pause.SIGN_IN
            or self._auth._store.session(self.system) is None
        )

    @property
    def remembered(self):
        return self._auth._store.remembered(self.system.realm)

    @property
    def ready(self):
        return self._client is not None and not self._stop.is_set()

    @property
    def busy(self):
        return self._future is not None and not self._future.done()

    def _emit(self, kind, **data):
        if listener := self.listener:
            listener(AuthEvent(self.system, kind, **data))

    def _check(self):
        if self._stop.is_set():
            raise CampusAuthError("本次校园服务请求已取消。")

    def respond(self, request_id: str, code: str | None) -> bool:
        with self._auth._lock:
            if not request_id or self._challenge != request_id or self._stop.is_set():
                return False
            self._challenge = None
            self._code = code
            self._verified.set()
            return True

    def _verify(self, image: bytes, challenge=None) -> str | None:
        with self._auth._lock:
            if self._stop.is_set() or not (challenge or self.listener):
                return None
            self._verified.clear()
            self._challenge = request_id = uuid4().hex
        try:
            if challenge:
                challenge(
                    AuthEvent(self.system, AuthKind.VERIFY, request_id=request_id, image=image)
                )
            else:
                self._emit(AuthKind.VERIFY, request_id=request_id, image=image)
            self._verified.wait(120)
            with self._auth._lock:
                return None if self._stop.is_set() else self._code
        finally:
            with self._auth._lock:
                self._challenge = self._code = None

    def _disconnect(self):
        self._client = None
        self._saved = None
        self._authenticated = False
        self._stack.close()

    def _invalidate_siblings(self, remembered: bool | None = None, *, account=None):
        # 同一身份更新时，清理其他系统的会话，并同步尚未登录的界面。
        with self._auth._lock:
            siblings = self._auth._siblings(self.system)
            for other in siblings:
                if remembered and other._saved and other._saved.account == account:
                    continue
                if other.ready:
                    other.stop(clear_session=False)
                if remembered and other.paused:
                    other._pause = _Pause.STOPPED
        if remembered is not None:
            for other in siblings:
                other._emit(AuthKind.ACCOUNT, remembered=remembered)

    def _save_cookies(self):
        if self._saved is None or not self.ready:
            return
        try:
            cookies = self._client.session_cookies()
            if not isinstance(cookies, tuple) or not cookies or cookies == self._saved.cookies:
                return
            current = SiteSession(self._saved.account, cookies)
            self._auth._store.save_session(self.system, current)
            self._saved = current
        except Exception:
            # 持久化失败不能把已完成的业务操作变成失败或导致重发。
            self._saved = None
            self._emit(
                AuthKind.ACCOUNT, remembered=True, warning="本次校园会话仅在应用运行期间有效。"
            )

    def _connect(self, credentials, interactive):
        self._check()
        self._emit(AuthKind.CONNECTING)
        if credentials is not None:
            if not interactive:
                raise CampusAuthError("只有主动登录才能提交校园凭据。")
            self._login(credentials)
            return

        # 普通请求只恢复当前站点的会话，不尝试密码登录。
        self._disconnect()
        saved = self._auth._store.session(self.system)
        if not saved:
            raise CampusAuthError("没有可复用的校园会话，请手动登录。")
        client = self._stack.enter_context(self._factory(self._stop.is_set))
        client.restore(saved)
        self._check()
        self._saved = saved
        self._client = client
        self._authenticated = True
        self._pause = None

    def _sign_in(self, credentials, challenge):
        try:
            return self._login(credentials, require_verified=True, challenge=challenge)
        except Exception:
            if not self.ready:
                self._pause = _Pause.SIGN_IN
            raise

    def _login(self, credentials, *, require_verified=False, challenge=None):
        realm = self.system.realm
        store = self._auth._store
        self._check()
        login = store.load(realm) if credentials is SavedLogin.USE else credentials
        if not isinstance(login, Credentials):
            raise CampusAuthError("请在校园账号窗口登录。")

        # 切换时先在独立客户端验证。取消验证码或登录失败不会提前清空原会话。
        warning = ""
        saved = None
        with ExitStack() as candidate:
            client = candidate.enter_context(self._factory(self._stop.is_set))
            verified = client.login(
                credentials=login, captcha=lambda image: self._verify(image, challenge), timeout=165
            )
            self._check()
            if not verified and require_verified:
                raise CampusAuthError("校方未验证新账号，未更改校园账号。")
            if verified:
                try:
                    if credentials is not SavedLogin.USE:
                        store.save_verified(realm, login)
                    if login.remember:
                        saved = SiteSession(login.account, ())
                except CampusAuthError as exc:
                    if require_verified:
                        raise CampusAuthError(
                            "无法更新本机登录信息，未切换账号。请检查系统凭据库。"
                        ) from None
                    warning = str(exc)
                if credentials is not SavedLogin.USE:
                    self._invalidate_siblings(
                        None if warning else login.remember, account=login.account
                    )
            elif login.remember:
                warning = "本次未验证输入的账号密码，未保存新凭据。"

            self._disconnect()
            self._stack = candidate.pop_all()
            self._saved = saved
            self._authenticated = bool(verified)
            self._client = client
            self._pause = None
        if verified or warning:
            self._emit(AuthKind.ACCOUNT, remembered=self.remembered, warning=warning)
        self._save_cookies()
        return warning

    def _run(self, operation, credentials, interactive, read_only):
        self._emit(AuthKind.STARTED, interactive=interactive)
        try:
            self._check()
            reuse = self.ready and credentials is None
            if not reuse:
                if credentials is None and (
                    self._pause == _Pause.SIGN_IN or (self.paused and not interactive)
                ):
                    raise CampusAuthError("后台登录已暂停，请手动登录。")
                self._connect(credentials, interactive)
            self._check()
            # 能打开公开列表，不代表校方已验证了要执行写操作的账号。
            if not read_only and not self._authenticated:
                raise CampusAuthError("未能核对校园身份，请重新登录后再操作。")
            result = operation(self._client)
            self._save_cookies()
            return result
        except Exception as exc:
            if isinstance(exc, SessionExpired) and not self._stop.is_set():
                try:
                    self._auth._store.clear_session(self.system)
                except CampusAuthError:
                    self._emit(AuthKind.ACCOUNT, remembered=True, warning="过期会话未能清除。")
            # 只在已登录且明确可恢复的业务错误后保留会话。
            if (
                self._client is None
                or isinstance(exc, CampusAuthError)
                or not isinstance(exc, self._recoverable)
            ):
                if not self._stop.is_set():
                    self._pause = _Pause.SIGN_IN
                self._disconnect()
            raise

    def request[T](
        self,
        operation: Callable[[C], T],
        *,
        credentials: Credentials | SavedLogin | None = None,
        interactive: bool = False,
        read_only: bool = False,
    ) -> Future[T] | None:
        if not callable(operation):
            raise TypeError("需要一个校园服务操作。")
        return self._submit(
            self._run,
            operation,
            credentials,
            interactive,
            read_only,
            changing=credentials is not None,
        )

    def forget(self):
        return self._auth.sign_out(forget=True, realm=self.system.realm)

    def _submit(self, fn, *args, changing):
        with self._auth._lock:
            if self._closed or self._auth._closed or self.busy or self.stopping:
                return None
            if any(
                (other.busy and (changing or other._changing)) or (changing and other.stopping)
                for other in self._auth._siblings(self.system)
            ):
                return None
            self._changing = changing
            self._stop.clear()
            self._future = job = self._pool.submit(fn, *args)
            job.add_done_callback(self._release)
            return job

    def _release(self, job):
        # 异常的 traceback 可能保留请求参数。认证服务不缓存完成后的 Future。
        with self._auth._lock:
            if self._future is job:
                self._future = None
                self._changing = False

    def stop(self, *, clear_session=True):
        """主动退出时删除对应站点会话，关闭应用时保留已授权的会话。"""
        with self._auth._lock:
            if self.stopping or self._closed:
                return
            self.stopping = True
            self._pause = _Pause.SIGN_IN if clear_session else _Pause.STOPPED
            self._stop.set()
            self._verified.set()
            self._pool.submit(self._finish, clear_session)

    def _finish(self, clear_session):
        try:
            self._disconnect()
            if clear_session:
                self._auth._store.clear_session(self.system)
        finally:
            self.stopping = False
            self._emit(AuthKind.STOPPED)

    def close(self):
        with self._auth._lock:
            if self._closed:
                return
            self.listener = None
            self._closed = True
            self._stop.set()
            self._verified.set()
            self._pool.submit(self._disconnect)
        self._pool.shutdown(wait=True)
