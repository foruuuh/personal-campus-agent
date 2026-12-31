"""收件箱和 Agent 共享单一登录会话。浏览器始终在同一后台线程创建、使用、释放。"""

import re
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from dataclasses import dataclass, field
from enum import StrEnum
from threading import Lock

from sqlalchemy.exc import SQLAlchemyError

from app.campus.identity import CampusAuthError, CampusSystem, ConnectionLost, SessionExpired
from app.campus.szu import BoardError, LoginRequired, NoticeInbox, SyncResult
from app.campus.szu.recommend import new_alerts, recommendations, refine_new
from app.campus.szu.schemas import BOARD_HOME, DetailFetch
from app.services.auth import AuthKind, CampusAuthService
from app.services.access import request_access
from app.services.contracts import InboxOptions
from app.services.records import storage


_NOTICE_LINK = re.compile(re.escape(BOARD_HOME) + r"view\.asp\?(?:id|nid|aid)=([0-9]{1,20})")


@dataclass(frozen=True, slots=True)
class NoticeRequest:
    key: str | None = None
    refresh: bool = False
    reuse_only: bool = False
    forget: bool = False
    peek: bool = False


class NoticeKind(StrEnum):
    START = "start"
    PROGRESS = "progress"
    VERIFY = "verify"
    ACCOUNT = "account"
    COMPLETE = "complete"
    FILTERED = "filtered"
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


def _notice_client(cancelled):
    # 终端只读本地公文时，无需安装 Playwright。
    from app.campus.szu import SZUNoticeClient

    return SZUNoticeClient(cancelled=cancelled, headless=True)


class NoticeService:
    def __init__(self, sessions, owner, auth: CampusAuthService):
        self._inbox = NoticeInbox(sessions, owner_id=owner)
        self._auth = auth
        self._filter_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="notice-filter")
        self._allow_model = False
        self._filter_epoch = 0
        self._session = auth.channel(
            CampusSystem.NOTICES, _notice_client, recoverable=(BoardError,)
        )
        self._session.listener = self._auth_event
        self._lock = Lock()
        self._future = None
        self._request_key = None
        self._interactive = False
        self._closed = False
        self.listener = None

    @property
    def ready(self):
        return self._session.ready

    @property
    def paused(self):
        return self._session.paused

    @property
    def connecting(self):
        return self._session.connecting

    @property
    def stopping(self):
        return self._session.stopping

    @storage
    def options(self):
        prefs = self._inbox.options()
        return InboxOptions(
            prefs.interval,
            prefs.personalized,
            prefs.desktop_alerts,
            prefs.last_sync,
            remembered=self._session.remembered,
            llm_filter=prefs.llm_filter,
        )

    @storage
    def should_restore(self, prefs=None):
        return bool(not self.active and self._session.automatic)

    @storage
    def needs_login(self, prefs):
        return self._session.needs_credentials()

    @property
    def interactive_login(self):
        return self.busy and not self.ready and self._interactive and not self.stopping

    @storage
    def configure(self, *, interval, personalized, desktop_alerts, llm_filter=False):
        self._inbox.configure(
            interval=interval, personalized=personalized, desktop_alerts=desktop_alerts,
            llm_filter=llm_filter,
        )
        if not llm_filter or not personalized:
            self._filter_epoch += 1

    def allow_model(self, enabled: bool):
        """本地模式优先于账号偏好，切换模式使尚未执行的批次失效。"""
        if self._allow_model != enabled:
            self._filter_epoch += 1
            self._allow_model = enabled

    def filter_updates(self, result: SyncResult) -> bool:
        """返回 True 表示稍后投递 FILTERED。独立于浏览器线程，不占用校园会话。"""
        if result.initial or not result.new_ids or not self._allow_model or self._closed:
            return False
        epoch = self._filter_epoch

        def active():
            return not self._closed and epoch == self._filter_epoch and not self._auth.changing

        def run():
            if not active():
                return
            try:
                success = refine_new(self._inbox, result, active=active)
            except Exception:
                # 兼容模型和存储故障时仍用本机匹配，不记含公文或兴趣的异常正文。
                success = False
            if active():
                self._emit(
                    NoticeKind.FILTERED, data=result,
                    text="" if success else "模型精筛暂不可用，未筛选的公文已按本机匹配。",
                )

        with self._lock:
            if self._closed:
                return False
            self._filter_pool.submit(run)
        return True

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
    def headlines(self):
        """仅从本地收件箱选取两条标题，无须检查账号状态。"""
        if self._inbox.options().personalized:
            page = self.page(recommended=True, offset=0, limit=2, unread_only=True)
            if page.items:
                return page.all_unread, tuple(item.title for item in page.items), True
        unread = self._inbox.unread_count()
        items = self._inbox.list_notices(unread_only=bool(unread), offset=0, limit=2)
        return unread, tuple(item.title for item in items), False

    @storage
    def preview(self, key):
        """只定位当前工作区里的标题，供简报跳转。"""
        items = self._inbox.list_notices(notice_ids=(key,), limit=1)
        return items[0] if items else None

    @storage
    def previews(self, links):
        """引用只取当前收件箱的列表字段，不打开正文、不改变已读状态。"""
        requested = {url: m[1] for url in links if (m := _NOTICE_LINK.fullmatch(url))}
        ids = tuple(dict.fromkeys(requested.values()))[:20]
        if not ids:
            return ()
        items = self._inbox.list_notices(notice_ids=ids, limit=len(ids))
        return tuple(item for item in items if item.url in requested)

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
        return self.ready or self.busy or self.stopping or self.connecting

    def _emit(self, kind, **kw):
        if listener := self.listener:
            listener(NoticeEvent(kind, **kw))

    def respond(self, request_id, code):
        return self._session.respond(request_id, code)

    def _auth_event(self, event):
        match event.kind:
            case AuthKind.STARTED:
                self._emit(NoticeKind.START, background=not event.interactive)
            case AuthKind.CONNECTING:
                self._emit(NoticeKind.PROGRESS, text="正在连接深大公文通…")
            case AuthKind.VERIFY:
                if self.listener:
                    self._emit(NoticeKind.VERIFY, data=event.image, request_id=event.request_id)
                else:
                    self.respond(event.request_id, None)
            case AuthKind.ACCOUNT:
                self._emit(NoticeKind.ACCOUNT, data=event.remembered, text=event.warning)
            case AuthKind.STOPPED:
                self._emit(NoticeKind.STOPPED)

    def _fetch(self, client, req):
        try:
            if req.key is None:
                self._emit(NoticeKind.PROGRESS, text="正在同步公文列表…")
                return self._inbox.sync(client, force=req.refresh)
            self._emit(NoticeKind.PROGRESS, text="正在读取公文正文…")
            return self._inbox.read_notice(
                req.key, client=client, refresh=req.refresh, mark_read=not req.peek
            )
        except LoginRequired:
            raise
        except BoardError:
            if not client.window_open:
                raise ConnectionLost("公文通连接已中断，请重新连接。") from None
            raise

    def _result(self, req, future):
        try:
            result = future.result()
        except SessionExpired as exc:
            message, status = str(exc), DetailFetch.LOGIN_REQUIRED
        except CampusAuthError as exc:
            message, status = str(exc), DetailFetch.UNAVAILABLE
        except BoardError as exc:
            if self.ready:
                self._emit(NoticeKind.RETRY, text=str(exc))
                return DetailFetch.UNAVAILABLE
            message, status = str(exc), DetailFetch.UNAVAILABLE
        except SQLAlchemyError:
            message, status = "无法读写本地收件箱，请稍后重试。", DetailFetch.UNAVAILABLE
        except Exception:
            message, status = "未能完成公文通请求，请稍后重试。", DetailFetch.UNAVAILABLE
        else:
            if req.forget:
                self._emit(NoticeKind.SIGNED_OUT)
                return None
            self._emit(
                NoticeKind.COMPLETE,
                data=None if req.peek else result,
                peek=req.peek,
                background=req.reuse_only,
            )
            return result if isinstance(result, SyncResult) else DetailFetch.READY
        self._emit(NoticeKind.FAILED, text=message, data=status)
        return status

    def submit(self, req: NoticeRequest):
        with self._lock:
            if self._closed or self.busy:
                return None
            self._interactive = not req.reuse_only and not req.forget
            self._request_key = req.key
            if req.forget:
                pending = self._session.forget()
            else:
                pending = self._session.request(
                    lambda client: self._fetch(client, req),
                    interactive=self._interactive,
                    read_only=True,
                    resume_read=True,
                )
            if pending is None:
                return None
            self._future = result = Future()
            result.set_running_or_notify_cancel()  # 取消请求需要通过 stop() 同时结束浏览器操作。

        def complete(future):
            try:
                outcome = self._result(req, future)
            except Exception:
                outcome = DetailFetch.UNAVAILABLE
            result.set_result(outcome)

        pending.add_done_callback(complete)
        return result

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
                if not self.ready and not self._session.automatic:
                    if self.paused and self._session.recoverable:
                        request_access(CampusSystem.NOTICES)
                        return DetailFetch.UNAVAILABLE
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
                result = future.result(timeout=0.2)
                if result == DetailFetch.UNAVAILABLE and self.paused:
                    request_access(CampusSystem.NOTICES)
                return result
            except TimeoutError:
                continue
        return DetailFetch.TIMEOUT

    def refresh(self, check):
        result = self._agent_request(None, check)
        if isinstance(result, SyncResult):
            return "部分栏目同步失败，结果可能不完整。" if result.failures else "已同步公文通。"
        if result == DetailFetch.LOGIN_REQUIRED:
            request_access(CampusSystem.NOTICES)
            return "公文通需要连接校园账号。以下为本地结果。"
        if result == DetailFetch.TIMEOUT:
            return "公文通仍在后台同步，先展示已有的本地结果。"
        if result == DetailFetch.BUSY:
            return "公文通正在处理其他请求，以下为本地结果。"
        return "暂时未能同步，以下为已有的本地结果。"

    def fetch_detail(self, key, check):
        result = self._agent_request(key, check)
        if result == DetailFetch.LOGIN_REQUIRED:
            request_access(CampusSystem.NOTICES)
        return result

    def stop(self, *, clear_session=True):
        if not self._closed:
            self._session.stop(clear_session=clear_session)

    def retire(self):
        self.listener = None
        self._closed = True
        self._filter_pool.shutdown(wait=False, cancel_futures=True)

    def close(self):
        with self._lock:
            if self._closed:
                return
            self.retire()
        self._session.close()
