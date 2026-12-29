"""本人操作的临时校方页面。浏览器和桌面各自留在自己的线程中。"""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass
from threading import Lock


class VerificationView:
    """只保留当前帧。取消、跳转或结束后，丢弃画面和未处理的本机输入。"""

    def __init__(self):
        self._lock = Lock()
        self._frame = None
        self._actions = []
        self._cancelled = self._finished = False

    @property
    def cancelled(self):
        with self._lock:
            return self._cancelled

    @property
    def finished(self):
        with self._lock:
            return self._finished

    def frame(self) -> bytes | None:
        with self._lock:
            return self._frame

    def publish(self, image: bytes | None):
        with self._lock:
            if not self._finished:
                self._frame = image
                if image is None:
                    self._actions.clear()

    def send(self, kind, *args):
        with self._lock:
            if not self._frame or self._finished:
                return
            if kind == "move" and self._actions and self._actions[-1][0] == kind:
                self._actions[-1] = (kind, args)
            elif len(self._actions) < 64:
                self._actions.append((kind, args))
            else:
                # 不能按原顺序交互时，避免延迟的点击落到下一页。
                self._end(True)

    def take_actions(self):
        with self._lock:
            actions, self._actions = self._actions, []
            return actions

    def _end(self, cancelled):
        self._actions.clear()
        self._frame = None
        self._finished = True
        self._cancelled |= cancelled

    def cancel(self):
        with self._lock:
            if not self._finished:
                self._end(True)

    def finish(self):
        with self._lock:
            self._end(False)


@dataclass(slots=True, repr=False)
class LoginPrompts:
    """仅在桌面主动登录或连接期间提供，兼容原来的图片验证码回调。"""

    image: Callable[[bytes], str | None]
    interactive: Callable[[], AbstractContextManager[VerificationView]]

    def __call__(self, image: bytes):
        return self.image(image)
