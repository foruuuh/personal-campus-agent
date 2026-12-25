"""收件箱和 Agent 共享单一登录会话。浏览器始终在同一后台线程创建、使用、释放。"""

from concurrent.futures import ThreadPoolExecutor, TimeoutError
from contextlib import ExitStack
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Event, Lock
from uuid import uuid4

from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu import BoardError, LoginRequired, NoticeInbox, SyncResult
from app.campus.szu.recommend import new_alerts, recommendations
from app.campus.szu.schemas import DetailFetch
from app.services.accounts import Credentials, LoginStore
from app.services.contracts import InboxOptions
from app.services.records import storage


@dataclass(frozen=True, slots=True)
class NoticeRequest:
    key: str | None = None
    refresh: bool = False
    reuse_only: bool = False
    credentials: Credentials | None = field(default=None, repr=False)
    forget: bool = False
    peek: bool = False


class NoticeKind(StrEnum):
    START = "start"
    PROGRESS = "progress"
    VERIFY = "verify"
    ACCOUNT = "account"
    COMPLETE = "complete"
    RETRY = "retry"
    FAILED = "failed"
    SIGNED_OUT = "signed_out"
    STOPPED = "stopped"


@dataclass(frozen=True, slots=True)
class NoticeEvent:
    kind: NoticeKind
    text: str = ""
    data: object = field(default=None, repr=False)
    background: bool = False
    peek: bool = False
    request_id: str = ""


@dataclass(frozen=True, slots=True)
class InboxPage:
    items: tuple
    matches: dict
    offset: int
    total: int
    unread: int
    all_unread: int
    empty: bool


class NoticeService:
    def __init__(self, sessions, owner):
        self._inbox = NoticeInbox(sessions, owner_id=owner)
        self._store = LoginStore(self._inbox)
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notice")
        self._lock = Lock()
        self._stop = Event()
        self._stack = ExitStack()
        self._client = None
        self._can_renew = False
        self._future = None
        self._request_key = None
        self._interactive = False
        self._closed = False
        self._challenge = None
        self._verified = Event()
        self._code = None
        self.ready = self.paused = self.stopping = False
        self.listener = None

    @storage
    def options(self):
        prefs = self._inbox.options()
        return InboxOptions(
            prefs.interval,
            prefs.personalized,
            prefs.desktop_alerts,
            prefs.last_sync,
            remembered=bool(prefs.login_ref),
        )

    def should_restore(self, prefs):
        return bool(prefs.interval and prefs.remembered and not self.active and not self.paused)

    def needs_login(self, prefs):
        return not self.ready and (self.paused or not prefs.remembered)

    @property
    def interactive_login(self):
        return self.busy and not self.ready and self._interactive and not self.stopping

    @storage
    def configure(self, *, interval, personalized, desktop_alerts):
        self._inbox.configure(
            interval=interval, personalized=personalized, desktop_alerts=desktop_alerts
        )

    @storage
    def page(self, *, recommended, offset, limit, **filters):
        matches = recommendations(self._inbox) if recommended else {}
        filters["notice_ids"] = tuple(matches) if recommended else None
        total = self._inbox.count(**filters)
        unread = self._inbox.count(**(filters | {"unread_only": True}))
        offset = min(offset, max(0, (total - 1) // limit * limit))
        items = self._inbox.list_notices(**filters, offset=offset, limit=limit)
        return InboxPage(
            tuple(items),
            matches,
            offset,
            total,
            unread,
            self._inbox.unread_count(),
            not items and self._inbox.count() == 0,
        )

    @storage
    def count(self, **filters):
        return self._inbox.count(**filters)

    @storage
    def unread_count(self, *, category=None):
        return self._inbox.unread_count(category=category)

    @storage
    def mark_all_read(self, **filters):
        return self._inbox.mark_all_read(**filters)

    @storage
    def mark_read(self, key, *, read):
        self._inbox.mark_read(key, read=read)

    @storage
    def read_notice(self, key):
        return self._inbox.read_notice(key)

    @storage
    def alert_count(self, result):
        return len(new_alerts(self._inbox, result))

    @property
    def busy(self):
        return self._future is not None and not self._future.done()

    @property
    def active(self):
        return self.ready or self.busy or self.stopping

    def _emit(self, kind, **kw):
        if listener := self.listener:
            listener(NoticeEvent(kind, **kw))

    def respond(self, request_id, code):
        with self._lock:
            if not request_id or self._challenge != request_id or self._stop.is_set():
                return False
            self._challenge = None
            self._code = code
            self._verified.set()
            return True

    def _verify(self, image):
        if self._stop.is_set() or not self.listener:
            return None
        with self._lock:
            if self._stop.is_set():
                return None
            self._verified.clear()
            self._challenge = uuid4().hex
        self._emit(NoticeKind.VERIFY, data=image, request_id=self._challenge)
        self._verified.wait(120)
        with self._lock:
            code, self._code = self._code, None
            self._challenge = None
            return None if self._stop.is_set() else code

    def _disconnect(self):
        self._client = None
        self.ready = False
        self._stack.close()

    def _connect(self, request):
        from app.campus.szu import SZUNoticeClient

        self._disconnect()
        login = request.credentials or self._store.load()
        self._emit(NoticeKind.PROGRESS, text="正在后台登录深大公文通…")
        client = self._stack.enter_context(
            SZUNoticeClient(cancelled=self._stop.is_set, headless=True)
        )
        submitted = client.login(
            credentials=login,
            captcha=None if request.reuse_only else self._verify,
            timeout=45 if request.reuse_only else 165,
        )
        self._can_renew = request.credentials is None
        if request.credentials and not self._stop.is_set():
            warning = ""
            if submitted:
                try:
                    self._store.save(login)
                    self._can_renew = login.remember
                except BoardError as exc:
                    warning = str(exc)
            elif login.remember:
                warning = "本次没有使用密码登录，未保存输入的凭据。"
            self._emit(NoticeKind.ACCOUNT, data=bool(self._inbox.options().login_ref), text=warning)
        self._client = client

    def _fetch(self, req):
        if req.key is None:
            self._emit(NoticeKind.PROGRESS, text="正在同步公文列表…")
            return self._inbox.sync(self._client, force=req.refresh)
        self._emit(NoticeKind.PROGRESS, text="正在读取公文正文…")
        return self._inbox.read_notice(
            req.key, client=self._client, refresh=req.refresh, mark_read=not req.peek
        )

    def _run(self, req):
        if self._stop.is_set():
            return DetailFetch.UNAVAILABLE
        self._emit(NoticeKind.START, background=req.reuse_only, peek=req.peek)
        try:
            if req.forget:
                self._disconnect()
                self._store.forget()
                self._emit(NoticeKind.SIGNED_OUT)
                return None
            existing = self._client is not None and not req.credentials
            if not existing:
                self._connect(req)
            if self._stop.is_set():
                return DetailFetch.UNAVAILABLE
            try:
                result = self._fetch(req)
            except LoginRequired:
                if not existing or not self._can_renew:
                    raise
                self._connect(req)
                result = self._fetch(req)
            except BoardError as exc:
                if not self._client.window_open:
                    raise LoginRequired("后台会话已结束，请重新同步。") from None
                self.ready = True
                self.paused = False
                self._emit(NoticeKind.RETRY, text=str(exc))
                return DetailFetch.UNAVAILABLE
            self.ready = True
            self.paused = False
            self._emit(
                NoticeKind.COMPLETE,
                data=None if req.peek else result,
                peek=req.peek,
                background=req.reuse_only,
            )
            return result if isinstance(result, SyncResult) else DetailFetch.READY
        except BoardError as exc:
            message = str(exc)
            status = (
                DetailFetch.LOGIN_REQUIRED
                if isinstance(exc, LoginRequired)
                else DetailFetch.UNAVAILABLE
            )
        except SQLAlchemyError:
            message, status = "无法读写本地收件箱，请稍后重试。", DetailFetch.UNAVAILABLE
        except Exception:
            message, status = "未能完成公文通请求，请稍后重试。", DetailFetch.UNAVAILABLE
        self.paused = True
        self._disconnect()
        self._emit(NoticeKind.FAILED, text=message, data=status)
        return status

    def submit(self, req):
        with self._lock:
            if self._closed or self.stopping or self.busy:
                return None
            if req.credentials or req.forget:
                self.ready = False
                self.paused = True
            self._stop.clear()
            self._request_key = req.key
            self._interactive = not req.reuse_only and not req.forget
            self._future = self._pool.submit(self._run, req)
            return self._future

    def _agent_request(self, key, check):
        check()
        with self._lock:
            if self.stopping or self._closed:
                return DetailFetch.UNAVAILABLE
            if self.busy:
                if key or self._request_key is not None:
                    return DetailFetch.BUSY
                future = self._future
            else:
                future = None
        if future is None:
            try:
                if not self.ready and (self.paused or not self._inbox.options().login_ref):
                    return DetailFetch.LOGIN_REQUIRED
                if key and not self._inbox.count(notice_ids=(key,)):
                    return DetailFetch.UNAVAILABLE
            except SQLAlchemyError:
                return DetailFetch.UNAVAILABLE
            future = self.submit(NoticeRequest(key, reuse_only=True, peek=key is not None))
            if future is None:
                return DetailFetch.BUSY
        for _ in range(425 if key else 225):
            check()
            try:
                return future.result(timeout=0.2)
            except TimeoutError:
                continue
        return DetailFetch.TIMEOUT

    def refresh(self, check):
        result = self._agent_request(None, check)
        if isinstance(result, SyncResult):
            return "部分栏目同步失败，结果可能不完整。" if result.failures else "已同步公文通。"
        if result == DetailFetch.LOGIN_REQUIRED:
            return "当前没有有效登录，请在公文通中手动同步。以下为本地结果。"
        if result == DetailFetch.BUSY:
            return "公文通正在处理其他请求，以下为本地结果。"
        return "暂时未能同步，以下为已有的本地结果。"

    def fetch_detail(self, key, check):
        return self._agent_request(key, check)

    def stop(self):
        with self._lock:
            if self.stopping or self._closed:
                return
            self.stopping = True
            self._stop.set()
            self._verified.set()
            self._pool.submit(self._finish)

    def _finish(self):
        try:
            self._disconnect()
        finally:
            self.paused = True
            self.stopping = False
            self._emit(NoticeKind.STOPPED)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self.listener = None
            self._closed = True
            self._stop.set()
            self._verified.set()
            self._pool.submit(self._disconnect)
        self._pool.shutdown(wait=True)
