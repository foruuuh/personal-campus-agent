"""当前对话的登录需求。只收集业务系统名，不接收凭据、工具参数或用户原话。"""

from contextlib import contextmanager
from contextvars import ContextVar

from app.campus.identity import CampusSystem


_requests: ContextVar[list[CampusSystem] | None] = ContextVar("campus_access", default=None)


@contextmanager
def collect_access():
    pending = []
    token = _requests.set(pending)
    try:
        yield pending
    finally:
        _requests.reset(token)


def request_access(system: CampusSystem):
    # 在等到业务 Future 的结果后，由调用方线程上报。定时同步不产生聊天卡片。
    pending = _requests.get()
    if pending is not None and system not in pending:
        pending.append(system)
