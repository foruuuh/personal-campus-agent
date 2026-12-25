"""应用级生命周期。只在这里组装各个服务和本机存储。"""

import logging
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Condition, get_ident
from time import monotonic

from alembic.util.exc import CommandError
from sqlalchemy.exc import SQLAlchemyError

from app.db.database import open_database
from app.db.history import INDEPENDENT, History
from app.memory.background import BackgroundMemory
from app.memory.consolidation import consolidate
from app.memory.store import MemoryStore
from app.services.auth import CampusAuthService
from app.services.contracts import ReviewItem, StorageError
from app.services.notices import NoticeService
from app.services.records import HistoryService, LongTermService, SessionService, storage
from app.services.shuttle import CampusShuttle
from app.services.sports import SportsService


class LearningService:
    def __init__(self, background, store):
        self._background = background
        self._store = store
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="memory")
        self._task = None
        self._last = 0

    @property
    def pending_count(self):
        return self._background.pending_count

    @storage
    def suggestions(self):
        return tuple(ReviewItem(item.id, item.preview) for item in self._background.suggestions())

    @storage
    def decide(self, item: ReviewItem, accept: bool):
        for pending in self._background.suggestions():
            if pending.id == item.id:
                return self._background.decide(pending, accept)
        return False

    def cancel(self):
        self._background.cancel()

    def tick(self):
        if self._task is None or self._task.done():
            self._task = self._pool.submit(self._consolidate)

    def _consolidate(self):
        try:
            config = self._store.options()
            if config.background and monotonic() - self._last >= config.interval:
                consolidate(self._store.sessions, self._store.owner)
                self._last = monotonic()
        except (SQLAlchemyError, ValueError):
            logging.getLogger("campus.trace").warning("本轮整理暂缓，下次自动重试。")

    def close(self):
        self._background.cancel(close=True)
        self._pool.shutdown(wait=True, cancel_futures=True)


class CampusService:
    def __init__(self, sessions, *, owner=1):
        self.owner = owner
        self._sessions = sessions
        self._history = History(sessions, owner_id=owner)
        self.history = HistoryService(self._history)
        self._background = BackgroundMemory(sessions, owner)
        store = MemoryStore(sessions, owner)
        self.learning = LearningService(self._background, store)
        self.long_term = LongTermService(store)
        self.auth = CampusAuthService(sessions, owner)
        self.notices = NoticeService(sessions, owner, self.auth)
        self.shuttle = CampusShuttle()
        self.sports = SportsService(self.auth, sessions, owner)
        self._closed = False
        self._runs = {}
        self._lifecycle = Condition()

    def session(self, scope=INDEPENDENT, *, temporary=False, personal_mode=True):
        if self._closed:
            raise RuntimeError("服务已关闭。")
        return SessionService(self, scope, temporary=temporary, personal_mode=personal_mode)

    @contextmanager
    def _active_turn(self, session, job):
        """同一会话串行，其他会话互相独立。调用客户端时不持有服务锁。"""
        with self._lifecycle:
            if self._closed:
                error = "服务已关闭。"
            elif session in self._runs:
                error = "当前会话还有一轮请求未结束。"
            else:
                error = None
                self._runs[session] = (job, get_ident())
        try:
            yield error
        finally:
            if error is None:
                with self._lifecycle:
                    del self._runs[session]
                    self._lifecycle.notify_all()

    def close(self):
        with self._lifecycle:
            if self._closed:
                return
            self._closed = True
            for job, _ in self._runs.values():
                job.cancel()
            # 允许从事件接收函数里关闭服务，避免等待本线程。
            self._lifecycle.wait_for(
                lambda: all(thread == get_ident() for _, thread in self._runs.values())
            )
        self.learning.close()
        self.shuttle.close()
        self.notices.close()
        self.auth.close()


@contextmanager
def open_service(path=None, *, owner=1):
    try:
        with open_database(path) as sessions:
            service = CampusService(sessions, owner=owner)
            try:
                yield service
            finally:
                service.close()
    except (SQLAlchemyError, CommandError):
        raise StorageError("无法打开本机存储。") from None
