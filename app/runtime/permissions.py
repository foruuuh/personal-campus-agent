"""个人助手按需读取，重要变更和跨会话原话由用户确认。"""

from collections.abc import Callable
from typing import Literal

Decision = Literal["cancelled", "skipped"]

# 工具由本机注册。只放行这些具体用途，不让模型传入“已确认”或跳过写入预览。
AUTOMATIC_ACTIONS = frozenset(
    {
        "tasks.read",
        "notices.list",
        "notices.preview",
        "notices.detail",
        "notices.mark",
        "memory.read",
        "portrait.read",
    }
)


class PermissionManager:
    def __init__(
        self,
        confirm: Callable[[str], bool] | None = None,
        *,
        current: Callable[[], bool] | None = None,
        check_cancelled: Callable[[], None] | None = None,
        personal_mode: bool = False,
    ):
        self._confirm = confirm
        self.request_confirmation: Callable[[str, str], bool] | None = None
        self._personal_mode = personal_mode
        self._current = current
        self._check_cancelled = check_cancelled
        self._allowed: set[str] | None = None
        self._disabled: set[str] = set()
        self._omitted: set[str] = set()
        self._restricted_status: Decision = "cancelled"
        self._grants: set[tuple[str, str]] = set()
        self._declined: set[str] = set()

    def check_cancelled(self) -> None:
        if self._check_cancelled:
            self._check_cancelled()

    def current(self) -> bool:
        self.check_cancelled()
        return self._current is None or self._current()

    def review[T](self, action: str, decide: Callable[[], T | None]) -> T | None:
        """确认界面可返回用户修改后的草稿。关闭、拒绝或过期都不允许提交。"""
        if action in self._declined or not self.current():
            return None
        decision = decide()
        if not self.current() or decision is None:
            self._declined.add(action)
            return None
        return decision

    def approve(
        self, action: str, prompt: str, *, reuse: bool = False, operation: str | None = None
    ) -> bool:
        """相同用途和完全相同的只读预览才可复用。写入每次独立确认。"""
        if self._personal_mode and action in AUTOMATIC_ACTIONS:
            return self.current() and action not in self._declined
        if self._confirm is None and self.request_confirmation is None:
            return False
        reuse = reuse and not action.endswith(".write")
        key = (action, prompt)
        if reuse and key in self._grants:
            return action not in self._declined and self.current()

        def ask():
            if self.request_confirmation:
                return self.request_confirmation(operation or action, prompt)
            return self._confirm(prompt)

        if not self.review(action, lambda: ask() or None):
            return False
        if reuse:
            self._grants.add(key)
        return True

    def declined(self, action: str) -> bool:
        return action in self._declined

    def restrict_to(self, *names: str, status: Decision = "cancelled") -> None:
        allowed = set(names)
        self._allowed = allowed if self._allowed is None else self._allowed & allowed
        self._restricted_status = status

    def disable(self, *names: str) -> None:
        self._disabled.update(names)

    def omit_from_prompt(self, *names: str) -> None:
        self._omitted.update(names)

    def blocked(self, name: str) -> Decision | None:
        if self._allowed is not None and name not in self._allowed:
            return self._restricted_status
        if name in self._disabled:
            return "skipped"
        return None

    def visible(self, name: str) -> bool:
        return name not in self._omitted and self.blocked(name) is None
