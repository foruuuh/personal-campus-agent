"""在 Agent 线程控制等待时限。网络线程只能收发一次请求，不能调用工具或写入会话。"""

from collections.abc import Callable
from queue import Empty, SimpleQueue
from threading import Event, Thread
from time import monotonic

# HTTP read timeout 只限制相邻两次网络读取。SSE 心跳不代表有新的模型输出。
IDLE_SECONDS = 30.0
REQUEST_SECONDS = 90.0
POLL_SECONDS = 0.1


class ModelTimeout(TimeoutError):
    """超过本次模型请求的等待预算，不再自动重发。"""


def receive(
    request: Callable,
    *,
    timeout: float,
    check_cancelled: Callable[[], None] | None = None,
    on_delta: Callable[[str], None] | None = None,
):
    """只有调用方消费分片。取消后即使 SDK 晚到，也没有输出或执行路径。"""
    inbox = SimpleQueue()
    stopped = Event()
    end = monotonic() + timeout
    idle = monotonic() + IDLE_SECONDS

    def post(kind, value=None):
        if stopped.is_set():
            raise InterruptedError
        inbox.put((kind, value))

    def read():
        try:
            if not stopped.is_set():
                post("done", request(post))
        except BaseException as exc:
            inbox.put(("error", exc))

    Thread(target=read, name="campus-model-io", daemon=True).start()
    close = None
    try:
        while True:
            if check_cancelled:
                check_cancelled()
            remaining = min(end, idle) - monotonic()
            if remaining <= 0:
                raise ModelTimeout
            try:
                kind, value = inbox.get(timeout=min(POLL_SECONDS, remaining))
            except Empty:
                continue
            if kind == "error":
                close = None
                raise value
            if kind == "done":
                close = None
                return value
            if kind == "close":
                close = value
                continue
            # 只有正文或函数参数算进展，心跳、空包不续期。
            idle = monotonic() + IDLE_SECONDS
            if kind == "delta" and on_delta is not None:
                on_delta(value)
    finally:
        stopped.set()
        if close:
            # 关闭底层连接也可能阻塞，不能让它卡住停止按钮。
            Thread(target=close, name="campus-model-close", daemon=True).start()
