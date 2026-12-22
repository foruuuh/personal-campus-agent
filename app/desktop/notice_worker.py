"""在专用线程内串行完成后台认证、同步、阅读及钥匙串操作。"""

from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from queue import Empty, Queue
from time import monotonic

from PySide6.QtCore import QThread, Signal
from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu import BoardError, LoginRequired, NoticeInbox, SZUNoticeClient
from app.campus.szu.auth import Credentials
from app.campus.szu.schemas import DetailFetch
from app.desktop.notice_account import LoginStore


@dataclass(frozen=True)
class NoticeRequest:
    key: str | None = None
    refresh: bool = False
    reuse_only: bool = False
    credentials: Credentials | None = field(default=None, repr=False)
    forget: bool = False
    peek: bool = False


class NoticeWorker(QThread):
    progress = Signal(str)
    completed = Signal(object)
    retryable = Signal(str)
    failed = Signal(str, object)
    verify = Signal(object, object)
    account_changed = Signal(bool, str)
    signed_out = Signal()

    def __init__(self, inbox: NoticeInbox):
        super().__init__()
        self.inbox = inbox
        self.store = LoginStore(inbox)
        self.can_renew = False
        self.requests: Queue[NoticeRequest | None] = Queue()

    def stop(self):
        self.requestInterruption()
        self.requests.put(None)

    def _verify(self, image: bytes) -> str | None:
        reply = Queue()
        self.verify.emit(image, reply)
        deadline = monotonic() + 120
        while not self.isInterruptionRequested() and monotonic() < deadline:
            try:
                return reply.get(timeout=0.2)
            except Empty:
                continue
        return None

    def _connect(self, stack: ExitStack, request: NoticeRequest):
        stack.close()
        login = request.credentials or self.store.load()
        self.progress.emit("正在后台登录深大公文通…")
        client = stack.enter_context(
            SZUNoticeClient(cancelled=self.isInterruptionRequested, headless=True)
        )
        submitted = client.login(
            credentials=login,
            captcha=None if request.reuse_only else self._verify,
            timeout=45 if request.reuse_only else 165,
        )
        self.can_renew = request.credentials is None
        if request.credentials and not self.isInterruptionRequested():
            warning = ""
            if submitted:
                try:
                    self.store.save(login)
                    self.can_renew = login.remember
                except BoardError as exc:
                    warning = str(exc)
            elif login.remember:
                warning = "本次没有使用密码登录，未保存输入的凭据。"
            self.account_changed.emit(bool(self.inbox.options().login_ref), warning)
        return client

    def _fetch(self, client, request):
        if request.key is None:
            self.progress.emit("正在同步公文列表…")
            return self.inbox.sync(client, force=request.refresh)
        self.progress.emit("正在读取公文正文…")
        return self.inbox.read_notice(
            request.key, client=client, refresh=request.refresh, mark_read=not request.peek
        )

    def run(self):
        with ExitStack() as stack:
            client = None
            while not self.isInterruptionRequested():
                request = self.requests.get()
                if request is None or self.isInterruptionRequested():
                    return
                try:
                    if request.forget:
                        stack.close()
                        client = None
                        self.store.forget()
                        self.signed_out.emit()
                        continue
                    existing = client is not None and request.credentials is None
                    if not existing:
                        client = self._connect(stack, request)
                    request = replace(request, credentials=None)
                    if self.isInterruptionRequested():
                        return
                    try:
                        result = self._fetch(client, request)
                    except LoginRequired:
                        # 只有旧会话过期才允许重新登录一次，不重复提交被拒绝的密码。
                        if not existing or not self.can_renew:
                            raise
                        client = self._connect(stack, request)
                        result = self._fetch(client, request)
                    except BoardError as exc:
                        if not client.window_open:
                            raise LoginRequired("后台会话已结束，请重新同步。") from None
                        self.retryable.emit(str(exc))
                        continue
                    self.completed.emit(result)
                except BoardError as exc:
                    status = (
                        DetailFetch.LOGIN_REQUIRED
                        if isinstance(exc, LoginRequired)
                        else DetailFetch.UNAVAILABLE
                    )
                    self.failed.emit(str(exc), status)
                except SQLAlchemyError:
                    self.failed.emit("无法读写本地收件箱，请稍后重试。", DetailFetch.UNAVAILABLE)
                except Exception:  # noqa: BLE001 - 原始异常可能包含认证信息
                    self.failed.emit("未能完成公文通请求，请稍后重试。", DetailFetch.UNAVAILABLE)
                else:
                    continue
                finally:
                    # 队列阻塞等待时不保留上一次输入的密码。
                    del request
                client = None
                stack.close()
