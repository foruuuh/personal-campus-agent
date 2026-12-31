"""站点连接的生命周期。所有浏览器操作回到创建它的工作线程。"""

from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field, replace
from enum import StrEnum
from threading import Event
from typing import TYPE_CHECKING, Protocol, runtime_checkable
from uuid import uuid4

from app.campus.identity import (
    CampusAuthError,
    CampusSystem,
    ConnectionLost,
    Credentials,
    Realm,
    SavedLogin,
    SessionExpired,
    SiteOffline,
    SiteSession,
)
from app.campus.verification import LoginPrompts, VerificationView
from app.services.workspaces import mask_account

if TYPE_CHECKING:
    from app.services.auth import CampusAuthService

_log = logging.getLogger(__name__)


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

    def restore(self, session: SiteSession, *, verification=None) -> None: ...

    def sso_cookies(self) -> tuple[dict, ...]: ...

    def restore_sso(self, session: SiteSession, *, verification=None) -> None: ...


@runtime_checkable
class PortalClient(Protocol):
    """使用办事大厅身份的客户端，业务编号和登录名可以不同。"""

    account: str
    portal_check: Callable[[str, str, bool], None] | None


class Pause(StrEnum):
    OFFLINE = "offline"  # 站点未响应。只允许启动时延迟补连一次。
    STOPPED = "stopped"  # 暂停后台恢复。
    WAIT_SSO = "wait_sso"  # 被另一站点的单点验证阻挡，本站还没尝试。
    SIGN_IN = "sign_in"  # 认证失败或凭据不再适用，下次请用户重新登录。


class AuthKind(StrEnum):
    STARTED = "started"
    CONNECTING = "connecting"
    VERIFY = "verify"
    ACCOUNT = "account"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True, repr=False)
class IdentityReview:
    login_label: str
    portal_label: str
    name: str
    workspace_label: str = ""


@dataclass(slots=True, repr=False)
class _PortalBinding:
    """仅在这一次校方认证中有效，不能用下一个请求的编号替换。"""

    uid: str | None = None
    alias_target: int | None = None


@dataclass(frozen=True, slots=True)
class AuthEvent:
    system: CampusSystem
    kind: AuthKind
    interactive: bool = False
    request_id: str = ""
    image: bytes = field(default=b"", repr=False)
    remembered: bool = False
    warning: str = ""
    view: VerificationView | None = field(default=None, repr=False)
    identity: IdentityReview | None = field(default=None, repr=False)


class AuthSession[C: LoginClient]:
    """浏览器与请求始终在同一工作线程运行。普通请求只能复用业务会话，绝不提交密码。"""

    def __init__(self, auth: CampusAuthService, system: CampusSystem, factory, recoverable):
        self._auth = auth
        self.system = system
        self._factory = factory
        self._recoverable = recoverable
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"szu-{system.value}")
        self._future: Future | None = None
        self._background: Future | None = None
        self._stack = ExitStack()
        self._client: C | None = None
        self._saved: SiteSession | None = None
        self._account = ""
        self._restoring = False
        self._authenticated = False
        self._changing = False
        self._closed = False
        self._stop = Event()
        self._verified = Event()
        self._challenge = self._code = None
        self._asking_identity = False
        self._view = None
        self.stopping = False
        self._pause: Pause | None = None
        self.listener: Callable[[AuthEvent], None] | None = None

    @property
    def paused(self) -> bool:
        if self._pause == Pause.WAIT_SSO:
            return self._auth._sso_paused
        return self._pause is not None

    @property
    def recoverable(self):
        if self.ready and self._authenticated:
            return True
        if self._pause == Pause.SIGN_IN:
            return False
        auth = self._auth
        if self.system.realm == Realm.CAS:
            if auth._spaces and not auth._label:
                return auth._store.legacy_session() and auth._store.has_session(self.system)
            if auth._sso is not None or auth._store.has_sso():
                return True
        return auth._store.has_session(self.system)

    @property
    def automatic(self):
        return not self.paused and not self._guest and self.recoverable

    @property
    def _guest(self):
        return self.system.realm == Realm.CAS and self._auth._spaces and not self._auth._label

    def needs_credentials(self, remembered=None) -> bool:
        return not self.recoverable

    @property
    def remembered(self):
        return self._auth._store.remembered(self.system.realm)

    @property
    def ready(self):
        return self._client is not None and not self._stop.is_set()

    @property
    def busy(self):
        return self._future is not None and not self._future.done()

    @property
    def connecting(self):
        job = self._background
        return self._restoring or (job is not None and not job.done())

    def connect_background(self, *, retry_offline=False):
        """同一站点只创建一个恢复任务，失败后等待用户处理。"""
        with self._auth._lock:
            if self._background and not self._background.done():
                return self._background
            retry = (
                retry_offline
                and self._pause == Pause.OFFLINE
                and not self._guest
                and self._auth._store.has_session(self.system)
            )
            if self.ready or self.busy or self.stopping or not (retry or self.automatic):
                return None
            job = self._submit(self._resume, changing=False)
            if job is not None and not job.done():
                self._background = job
            return job

    def _emit(self, kind, **data):
        if listener := self.listener:
            listener(AuthEvent(self.system, kind, **data))

    def _check(self):
        if self._stop.is_set():
            raise CampusAuthError("本次校园服务请求已取消。")

    def respond(self, request_id: str, code: str | bool | None) -> bool:
        with self._auth._lock:
            if not request_id or self._challenge != request_id or self._stop.is_set():
                return False
            if self._view is not None:
                if code is not None:
                    return False
                self._view.cancel()
                return True
            if code is not None:
                if self._asking_identity and code is not True:
                    return False
                if not self._asking_identity and not isinstance(code, str):
                    return False
            self._challenge = None
            self._code = code
            self._verified.set()
            return True

    def _prompts(self, challenge):
        def image(data):
            return self._verify(data, challenge)

        if not challenge:
            return image
        return LoginPrompts(image, lambda: self._interactive(challenge))

    @contextmanager
    def _interactive(self, challenge):
        view = VerificationView()
        with self._auth._lock:
            self._check()
            if self._challenge:
                raise CampusAuthError("已有身份验证正在进行。")
            self._view = view
            self._challenge = uuid4().hex
            event = AuthEvent(self.system, AuthKind.VERIFY, request_id=self._challenge, view=view)
        try:
            challenge(event)
            yield view
            self._check()
        finally:
            view.finish()
            with self._auth._lock:
                self._challenge = self._view = None
        if view.cancelled:
            raise CampusAuthError("已取消校方验证，未重复提交密码。")

    def _verify(self, image: bytes, challenge=None, *, identity: IdentityReview | None = None):
        with self._auth._lock:
            if self._stop.is_set() or not (challenge or self.listener):
                return None
            if self._challenge:
                raise CampusAuthError("已有身份验证正在进行。")
            self._verified.clear()
            self._asking_identity = identity is not None
            self._challenge = request_id = uuid4().hex
        try:
            if challenge:
                challenge(
                    AuthEvent(
                        self.system,
                        AuthKind.VERIFY,
                        request_id=request_id,
                        image=image,
                        identity=identity,
                    )
                )
            else:
                self._emit(AuthKind.VERIFY, request_id=request_id, image=image)
            self._verified.wait(120)
            with self._auth._lock:
                return None if self._stop.is_set() else self._code
        finally:
            with self._auth._lock:
                self._challenge = self._code = None
                self._asking_identity = False

    @contextmanager
    def _portal_identity(self, client, account, challenge=None):
        """只在本次认证中安装核对回调。恢复会话不能创建新的异号绑定。"""
        spaces = self._auth._spaces
        binding = _PortalBinding()
        if not spaces or self.system != CampusSystem.SPORTS or not isinstance(client, PortalClient):
            yield binding
            return

        def check(uid: str, name: str, submitted: bool):
            self._check()
            if binding.uid is not None:
                raise CampusAuthError("收到重复的校园身份核对请求，已停止连接。")
            match = spaces.portal_matches(account, uid)
            workspace_label = ""
            if match is False:
                # 同一校方身份可以使用学号或工号登录，仅首次主动验证可新增登录名。
                target = (
                    spaces.portal_alias_target(account, uid) if submitted and challenge else None
                )
                if target is None or not (workspace_label := spaces.label(target)):
                    raise CampusAuthError("办事大厅身份与已绑定账号不一致，已停止连接。")
                binding.alias_target = target
            if workspace_label or (match is None and uid != account.strip()):
                if not submitted or not challenge or not (name or workspace_label):
                    raise CampusAuthError("办事大厅编号与登录账号不一致，无法核对本人身份。")
                review = IdentityReview(
                    mask_account(account), mask_account(uid), name, workspace_label
                )
                if self._verify(b"", challenge, identity=review) is not True:
                    raise CampusAuthError("未确认校园身份，已取消本次登录。")
                self._check()
            binding.uid = uid

        client.portal_check = check
        try:
            yield binding
            if not binding.uid or client.account != binding.uid:
                raise CampusAuthError("办事大厅未返回已核对的身份，未更改校园账号。")
        finally:
            client.portal_check = None

    def _disconnect(self):
        self._client = None
        self._saved = None
        self._account = ""
        self._authenticated = False
        self._stack.close()

    def _invalidate_siblings(self, login):
        closing = []
        with self._auth._lock:
            siblings = self._auth._siblings(self.system)
            for other in siblings:
                if other.ready and other._account == login.account:
                    other._saved = SiteSession(login.account, ()) if login.persistent else None
                    continue
                if other.ready:
                    pending = other.stop(clear_session=False)
                    if pending is not None:
                        closing.append(pending)
                other._pause = None
        # 在认证工作线程等待旧账号的浏览器退出，避免新账号错过唯一一次自动恢复。
        for pending in closing:
            pending.result()
        for other in siblings:
            other._emit(AuthKind.ACCOUNT, remembered=login.remember)

    def _save_cookies(self, *, refresh_sso=False):
        if not self.ready or not self._authenticated:
            return ""
        auth = self._auth
        failed = False
        # 只有新认证和单点跳转才可更新共享票据，历史站点不能覆盖新票据。
        if refresh_sso and self.system.realm == Realm.CAS:
            try:
                export = getattr(self._client, "sso_cookies", None)
                cookies = export() if export else ()
                if isinstance(cookies, tuple) and cookies:
                    current = SiteSession(self._account, cookies)
                    auth._sso = current
                    auth._sso_paused = False
                    if self._saved is not None:
                        auth._store.save_sso(current)
            except Exception:
                failed = True
        # 共享票据存储失败时仍尝试保存本站。不能把已完成的业务操作变成失败。
        if self._saved is not None:
            try:
                cookies = self._client.session_cookies()
                if isinstance(cookies, tuple) and cookies and cookies != self._saved.cookies:
                    current = SiteSession(self._account, cookies)
                    auth._store.save_session(self.system, current)
                    self._saved = current
            except Exception:
                self._saved = None
                failed = True
        if failed:
            warning = "部分会话未能保存，重启后可能需要重新连接。"
            self._emit(AuthKind.ACCOUNT, remembered=self.remembered, warning=warning)
            return warning
        return ""

    def _restore(self, *, legacy=False, challenge=None):
        """先试目标站点，失效后只接受一次校方单点跳转。此处不执行任何业务操作。"""
        auth = self._auth
        store = auth._store
        if self._guest and not (legacy and store.legacy_session()):
            raise SessionExpired("请先登录校园账号。")
        site = store.session(self.system)
        if site is not None:
            try:
                return self._restore_one(site, legacy=legacy, challenge=challenge)
            except SessionExpired:
                self._check()
                store.clear_session(self.system)
        if self.system.realm == Realm.CAS and not legacy:
            # 不同站点并行恢复时，只串行化共享票据的读取和刷新，不锁住桌面。
            with auth._sso_lock:
                self._check()
                if auth._sso_paused and challenge is None:
                    self._pause = Pause.WAIT_SSO
                    raise CampusAuthError("校园单点连接已暂停，请在校园账号中手动恢复。")
                shared = auth._sso or store.sso()
                if shared is not None:
                    try:
                        warning = self._restore_one(shared, shared=True, challenge=challenge)
                    except SessionExpired:
                        self._check()
                        if auth._sso is None or auth._sso == shared:
                            auth._sso = None
                            auth._sso_paused = False
                            store.clear_sso()
                    except Exception:
                        # 额外验证、限流或网络异常时，其他站点不能紧接着再试同一票据。
                        if not self._stop.is_set() and (auth._sso is None or auth._sso == shared):
                            auth._sso_paused = True
                        raise
                    else:
                        auth._sso_paused = False
                        return warning
        raise SessionExpired("校园会话已失效，请手动登录。")

    def _restore_one(self, saved, *, legacy=False, shared=False, challenge=None):
        auth = self._auth
        realm = self.system.realm
        if (
            realm == Realm.CAS
            and auth._spaces
            and not legacy
            and not auth._spaces.matches(auth._owner, saved.account)
        ):
            raise SessionExpired("当前工作区和已保存会话不一致，请重新登录。")
        with ExitStack() as candidate:
            client = candidate.enter_context(self._factory(self._stop.is_set))
            restore = client.restore_sso if shared else client.restore
            with self._portal_identity(client, saved.account):
                if challenge:
                    restore(saved, verification=self._prompts(challenge))
                else:
                    restore(saved)
            self._check()
            if legacy or auth._store.legacy_session(realm):
                auth._store.bind_legacy(realm, saved.account)
            if legacy:
                auth._activate(saved.account, True)
            self._disconnect()
            self._stack = candidate.pop_all()
            self._account = saved.account
            self._client = client
            self._authenticated = True
            self._pause = None
            if not auth._spaces or auth._persistent or realm != Realm.CAS:
                self._saved = SiteSession(saved.account, ()) if shared else saved
            # 主动恢复本站也可能经过本人额外验证，校方可在此时签发新的 CAS 票据。
            return self._save_cookies(refresh_sso=shared or challenge is not None)

    def _resume(self, legacy=False, challenge=None):
        self._check()
        if self.ready and self._authenticated:
            return ""
        if self._pause == Pause.SIGN_IN:
            raise SessionExpired("请手动登录校园账号。")
        offline_retry = self._pause == Pause.OFFLINE
        self._restoring = True
        self._pause = None
        self._emit(AuthKind.CONNECTING)
        try:
            return self._restore(legacy=legacy, challenge=challenge)
        except SiteOffline:
            self._pause = Pause.STOPPED if offline_retry or challenge else Pause.OFFLINE
            raise
        except SessionExpired:
            self._pause = Pause.SIGN_IN
            raise
        except Exception as exc:
            if self._pause != Pause.WAIT_SSO:
                self._pause = Pause.STOPPED
            if isinstance(exc, (CampusAuthError, *self._recoverable)):
                raise CampusAuthError(str(exc)) from None
            raise CampusAuthError("暂时无法恢复连接，已保留会话，请稍后重试。") from None
        finally:
            self._restoring = False

    def _sign_in(self, credentials, challenge, keep_session):
        _log.info("开始登录 %s", self.system.value)
        try:
            same_account = (
                isinstance(credentials, Credentials)
                and self._auth._spaces
                and self._auth._spaces.matches(self._auth._owner, credentials.account)
            )
            if same_account and self.ready and self._authenticated:
                return "当前账号已连接，未重新提交密码或更改保存选项。"
            # 普通连接始终只恢复会话。恢复已经失败时，用户再次明确登录
            # 才可校验新凭据，不能让登录按钮无限重走失败的恢复流程。
            if (
                (same_account or credentials is SavedLogin.USE)
                and self._pause != Pause.STOPPED
                and self.recoverable
            ):
                return self._resume(bool(self._guest), challenge)
            return self._login(
                credentials, require_verified=True, challenge=challenge, keep_session=keep_session
            )
        except Exception as exc:
            # 仅记录类型，不记录异常参数、表单、网址或账号。
            _log.info("登录中断 %s", type(exc).__name__)
            if not self.ready and self._pause is None and not self.recoverable:
                self._pause = Pause.SIGN_IN
            # 已注册的站点异常只含可展示的提示。保留 SessionExpired 等认证类型，
            # 不传递 Playwright、凭据库或数据库异常的原文。
            if isinstance(exc, self._recoverable) and not isinstance(exc, CampusAuthError):
                raise CampusAuthError(str(exc)) from None
            raise

    def _login(self, credentials, *, require_verified=False, challenge=None, keep_session=None):
        realm = self.system.realm
        auth = self._auth
        store = auth._store
        self._check()
        saved_login = credentials is SavedLogin.USE
        login = store.load(realm) if saved_login else credentials
        if not isinstance(login, Credentials) or not login.account.strip() or not login.password:
            raise CampusAuthError("请在校园账号窗口登录。")
        if keep_session is not None:
            login = replace(login, keep_session=keep_session)
        # 在单独的浏览器上下文验证新身份。失败时，不释放现有连接。
        warning = ""
        with ExitStack() as candidate:
            client = candidate.enter_context(self._factory(self._stop.is_set))
            with self._portal_identity(
                client, login.account, challenge if require_verified else None
            ) as portal:
                verified = client.login(
                    credentials=login, captcha=self._prompts(challenge), timeout=165
                )
            self._check()
            if not verified and (require_verified or auth._spaces):
                raise CampusAuthError("校方未验证新账号，未更改校园账号。")
            if verified:
                _log.info("已进入校方服务，开始关联本机工作区")
                owner = None
                if realm == Realm.CAS and auth._spaces:
                    # 在替换旧会话前，在写事务中复核唯一性。此处尚未激活工作区。
                    owner = auth._spaces.owner_for(
                        login.account, portal_uid=portal.uid, alias_target=portal.alias_target
                    )
                    self._check()
                try:
                    store.save_verified(realm, login, saved=saved_login)
                except CampusAuthError as exc:
                    if require_verified or auth._spaces:
                        raise CampusAuthError(
                            "无法更新本机登录信息，未切换账号。请检查系统凭据库。"
                        ) from None
                    warning = str(exc)
                # 确认新身份后，撤销旧连接的访问权，再向业务层发布新工作区。
                self._invalidate_siblings(login)
                if realm == Realm.CAS:
                    auth._sso = None
                    auth._sso_paused = False
                    self._disconnect()
                    try:
                        auth._activate(login.account, login.persistent, owner=owner)
                        _log.info("本机工作区已激活")
                    except Exception:
                        self._pause = Pause.SIGN_IN
                        raise CampusAuthError("无法打开账号工作区，已停止校园服务。") from None
            elif login.remember:
                warning = "本次未验证输入的账号密码，未保存新凭据。"
            if self._client is not None:
                self._disconnect()
            self._stack = candidate.pop_all()
            self._account = login.account if verified else ""
            self._saved = SiteSession(login.account, ()) if verified and login.persistent else None
            self._authenticated = bool(verified)
            self._client = client
            self._pause = None
        warning = self._save_cookies(refresh_sso=True) or warning
        if verified and login.persistent and not warning:
            try:
                if not store.has_session(self.system) and not (
                    realm == Realm.CAS and store.has_sso()
                ):
                    warning = "本次已登录，但没有可保存的会话，重启后需重新连接。"
            except Exception:
                warning = "本次已登录，无法确认会话是否已保存，重启后可能需要重新连接。"
        if verified or warning:
            self._emit(AuthKind.ACCOUNT, remembered=self.remembered, warning=warning)
        return warning

    def _has_sso(self):
        auth = self._auth
        return self.system.realm == Realm.CAS and (auth._sso is not None or auth._store.has_sso())

    def _can_reconnect(self, error):
        # 已失效的站点票据不能再次尝试。浏览器进程退出时，站点票据仍可能有效。
        if isinstance(error, ConnectionLost) and self._auth._store.has_session(self.system):
            return True
        return not self._auth._sso_paused and self._has_sso()

    def _run(self, operation, credentials, interactive, read_only, resume_read):
        self._emit(AuthKind.STARTED, interactive=interactive)
        if self._guest:
            raise SessionExpired("请先连接校园账号。")
        started = False
        try:
            self._check()
            if credentials is not None:
                if not interactive:
                    raise CampusAuthError("只有主动登录才能提交校园凭据。")
                self._login(credentials)
            elif not self.ready:
                if self._pause == Pause.SIGN_IN:
                    raise SessionExpired("请手动登录校园账号。")
                if self.paused and not interactive:
                    raise CampusAuthError("后台恢复已暂停，请手动连接。")
                self._resume()
            self._check()
            # 能打开公开列表，不代表校方已验证了要执行写操作的账号。
            if not read_only and not self._authenticated:
                raise CampusAuthError("未能核对校园身份，请重新登录后再操作。")
            started = True
            try:
                result = operation(self._client)
            except (SessionExpired, ConnectionLost) as exc:
                self._check()
                if not resume_read or not self._can_reconnect(exc):
                    raise
                # 仅可安全重复的查询允许一次恢复。恢复失败交给 _resume 暂停，
                # 第二次查询在此 except 外层收尾，绝不再次重试。
                started = False
                if isinstance(exc, SessionExpired):
                    self._auth._store.clear_session(self.system)
                self._disconnect()
                self._resume()
                self._check()
                started = True
                result = operation(self._client)
            self._save_cookies()
            return result
        except Exception as exc:
            if started and isinstance(exc, SessionExpired) and not self._stop.is_set():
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
                    if isinstance(exc, SessionExpired):
                        self._pause = (
                            Pause.STOPPED if started and self._has_sso() else Pause.SIGN_IN
                        )
                    elif not self.paused:
                        self._pause = Pause.STOPPED
                self._disconnect()
            raise

    def request[T](
        self,
        operation: Callable[[C], T],
        *,
        credentials: Credentials | SavedLogin | None = None,
        interactive: bool = False,
        read_only: bool = False,
        resume_read: bool = False,
    ) -> Future[T] | None:
        if not callable(operation):
            raise TypeError("需要一个校园服务操作。")
        if credentials is not None and self._auth._spaces:
            raise CampusAuthError("请通过校园账号中心登录。")
        if resume_read and (not read_only or credentials is not None):
            raise ValueError("仅无凭据的只读查询可在连接中断后续查。")
        return self._submit(
            self._run,
            operation,
            credentials,
            interactive,
            read_only,
            resume_read and self.ready and self._authenticated and not self.connecting,
            changing=credentials is not None,
            wait_for_connection=read_only and credentials is None,
        )

    def forget(self):
        return self._auth.sign_out(forget=True, realm=self.system.realm)

    def _after_connection(self, connection, operation, *args):
        # 同一单线程队列，执行到这里时恢复已结束。失败直接传递，禁止再走一遍恢复。
        connection.result()
        self._check()
        return operation(*args)

    def _submit(self, fn, *args, changing, wait_for_connection=False):
        with self._auth._lock:
            joining = (
                wait_for_connection
                and self._background is not None
                and self._future is self._background
                and not self._background.done()
            )
            if (
                self._closed
                or self._auth._closed
                or (self.busy and not joining)
                or self.stopping
                or self._auth._exiting
            ):
                return None
            if changing and self._auth._idle and not self._auth._idle():
                return None
            if any(
                (other.busy and (changing or other._changing)) or (changing and other.stopping)
                for other in self._auth._siblings(self.system)
            ):
                return None
            self._changing = changing
            self._stop.clear()
            if joining:
                args = (self._background, fn, *args)
                fn = self._after_connection
            self._future = job = self._pool.submit(fn, *args)
            job.add_done_callback(self._release)
            return job

    def _release(self, job):
        # 异常的 traceback 可能保留请求参数。认证服务不缓存完成后的 Future。
        with self._auth._lock:
            if self._background is job:
                self._background = None
            if self._future is job:
                self._future = None
                self._changing = False

    def stop(self, *, clear_session=True):
        """主动退出时删除对应站点会话，关闭应用时保留已授权的会话。"""
        with self._auth._lock:
            if self.stopping or self._closed:
                return
            self.stopping = True
            self._pause = Pause.SIGN_IN if clear_session else Pause.STOPPED
            self._stop.set()
            self._verified.set()
            return self._pool.submit(self._finish, clear_session)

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
