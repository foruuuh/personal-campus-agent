"""聊天入口。各业务模块按会话和权限注册工具。"""

from collections.abc import Callable

from app.agent_loop import AgentLoop
from app.permissions import PermissionManager
from app.tool_executor import AgentLoopError, UnknownToolError
from app.tool_registry import ToolRegistry

__all__ = [
    "AgentLoopError",
    "UnknownToolError",
    "build_registry",
    "registry",
    "run_with_tools",
]


def build_registry(permissions: PermissionManager | None = None) -> ToolRegistry:
    return ToolRegistry(permissions)


registry = build_registry()


def run_with_tools(
    messages: list[dict],
    request: Callable,
    *,
    max_tool_rounds: int = 8,
    tools: ToolRegistry = registry,
) -> str:
    return AgentLoop(request, tools, max_tool_rounds=max_tool_rounds).run(messages)
