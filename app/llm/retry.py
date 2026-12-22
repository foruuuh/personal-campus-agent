"""只重试当前模型请求，不重跑记忆授权或工具。"""

import logging
import math
import time
from collections.abc import Callable
from email.utils import parsedate_to_datetime

from openai import APIConnectionError, APIStatusError

logger = logging.getLogger("campus.trace")
MAX_RETRIES = 2
MAX_WAIT_SECONDS = 10


def _retry_after(header: str | None) -> float | None:
    if not header:
        return None
    try:
        seconds = float(header)
    except ValueError:
        try:
            seconds = parsedate_to_datetime(header).timestamp() - time.time()
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return seconds if math.isfinite(seconds) and seconds >= 0 else None


def request_with_retry[T](send: Callable[[], T]) -> T:
    retries = 0
    while True:
        try:
            return send()
        except (APIConnectionError, APIStatusError) as exc:
            if retries >= MAX_RETRIES:
                raise
            delay = float(2**retries)
            reason = type(exc).__name__
            if isinstance(exc, APIStatusError):
                code = exc.status_code
                if code not in (408, 429) and not 500 <= code < 600:
                    raise
                reason = f"HTTP {code}"
                wait = _retry_after(exc.response.headers.get("retry-after"))
                if wait is not None and wait > MAX_WAIT_SECONDS:
                    raise  # 服务端要求等待较久，交给用户稍后再试。
                if wait is not None:
                    delay = wait
            retries += 1
            logger.info(
                "[Retry] %s，%g 秒后重试当前模型请求（%d/%d）",
                reason,
                delay,
                retries,
                MAX_RETRIES,
            )
            time.sleep(delay)
