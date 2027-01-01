"""外部服务的连接。SDK 只有异步接口，全部连接放在一个后台线程的事件循环里。

连接慢、断开或报错只影响外部工具，不影响正常对话。
"""

import asyncio
import logging
import os
import sys
from collections.abc import Callable
from concurrent.futures import CancelledError, Future, wait
from dataclasses import dataclass, field
from importlib.util import find_spec
from math import ceil
from pathlib import Path
from threading import Event, Lock, Thread
from time import monotonic

from app.core.budget import BASE_DIR
from app.mcp.config import ServerConfig, available_servers, expand, save_enabled
from app.mcp.tools import MAX_DEFINITION_TOKENS, ExternalTool, RateLimit, select, to_result
from app.tools.result import ToolResult

logger = logging.getLogger("campus.trace")
# 首次用 uvx 启动时要下载服务本身，留足时间。
CONNECT_SECONDS = 120
RETRY_SECONDS = 60
# 只为通常的热启动留出时间。冷启动由模型按需等待，不拖慢无关问题。
GRACE_SECONDS = 1.0
CLOSE_SECONDS = 6
MAX_PAGES = 10


@dataclass(eq=False)
class Link:
    """一个服务的连接状态。client 只在后台循环里使用。"""

    name: str
    config: ServerConfig
    state: str = "idle"
    problem: str = ""
    tools: list[ExternalTool] = field(default_factory=list)
    refused: dict[str, str] = field(default_factory=dict)
    offered: list = field(default_factory=list)
    client: object | None = None
    task: asyncio.Task | None = None
    stop: asyncio.Event | None = None
    pending: dict[Future, ExternalTool] = field(default_factory=dict)
    settled: Event = field(default_factory=Event)
    patience: float = 0
    retry_at: float = 0

    def revoke(self, *, all_tools: bool = False) -> None:
        """调用方持锁。取消已排队和执行中的请求，不影响仍然允许的工具。"""
        for future, tool in self.pending.items():
            if all_tools or not any(t is tool for t in self.tools):
                future.cancel()

    def update_tools(self) -> None:
        """同一连接内保留未变更的授权。撤销再开启会产生新的工具对象。"""
        chosen, self.refused = select(self.name, self.config, self.offered)
        prior = {tool.name: tool for tool in self.tools}
        self.tools = [prior[t.name] if prior.get(t.name) == t else t for t in chosen]


def _describe(exc: BaseException) -> str:
    """只说明类别。网络异常的原文常带完整地址，其中可能有密钥。"""
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    if isinstance(exc, (FileNotFoundError, PermissionError)):
        return "找不到或无法运行启动命令"
    if isinstance(exc, TimeoutError):
        return "连接超时"
    return f"连接失败（{type(exc).__name__}）"


class MCPService:
    def __init__(
        self,
        servers: dict[str, ServerConfig] | None = None,
        *,
        connect: Callable | None = None,
        workdir: Path | None = None,
    ):
        problems = {}
        if servers is None:
            servers, problems = available_servers()
        self.problems = problems
        for name, reason in problems.items():
            logger.warning("[MCP] 配置有误，已跳过 %s：%s", name, reason)
        # 未开启的服务也保留在列表里，供界面显示和开启。
        self.links = [Link(name, c) for name, c in servers.items()]
        self._retired: list[Link] = []
        self._connect = connect or self._open
        self._workdir = workdir or BASE_DIR / ".local" / "mcp"
        self._lock = Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: Thread | None = None
        self._closed = False
        self._paused = False
        self._over_budget = ""
        self._limited_until: dict[str, float] = {}

    @property
    def active(self) -> list[Link]:
        return [link for link in self.links if link.config.enabled]

    @property
    def paused(self) -> bool:
        return self._paused

    def retry_after(self, server: str) -> int:
        return max(0, ceil(self._limited_until.get(server, 0) - monotonic()))

    def set_enabled(self, name: str, enabled: bool, *, feature: int | None = None) -> None:
        """保存服务或其中一项功能的开关并立即生效。写入失败时抛出 OSError 或 ValueError，状态不变。"""
        with self._lock:
            index = next(i for i, link in enumerate(self.links) if link.name == name)
            old = self.links[index]
            current = old.config if feature is None else old.config.features[feature]
            if self._closed or current.enabled == enabled:
                return
            try:
                save_enabled(name, enabled, feature)
            except (KeyError, TypeError, IndexError):
                raise ValueError("mcp.json 已被改动，请重启应用后再试") from None
            changed = current.model_copy(update={"enabled": enabled})
            if feature is not None:
                features = [*old.config.features]
                features[feature] = changed
                changed = old.config.model_copy(update={"features": features})
                if old.state in {"connecting", "ready"}:
                    # 功能开关只影响工具筛选，不重启正在下载或已经连接的服务。
                    old.config = changed
                    if old.state == "ready":
                        old.update_tools()
                        old.revoke()
                    return
            self._replace(index, changed)
        if changed.enabled and not self._paused:
            self.start()

    def allow(self, on: bool) -> None:
        """仅切换本次运行的外部连接，不改用户保存的开关。"""
        with self._lock:
            if self._closed:
                return
            self._paused = not on
            if self._paused:
                for index, link in enumerate(self.links):
                    if link.state != "idle":
                        self._replace(index, link.config)
        if on:
            self.start()

    def _replace(self, index: int, config: ServerConfig) -> None:
        """调用方持锁。先撤销旧连接的授权，再由后台线程释放传输资源。"""
        old = self.links[index]
        self.links[index] = Link(old.name, config)
        old.revoke(all_tools=True)
        old.settled.set()
        if old.state != "idle" and self._loop:
            self._retired = [x for x in self._retired if x.task and not x.task.done()]
            self._retired.append(old)
            self._loop.call_soon_threadsafe(self._end, old)

    def start(self) -> None:
        """在后台连接，立即返回。重复调用只会重试已断开且过了等待期的服务。"""
        with self._lock:
            if self._closed or self._paused or not self.active:
                return
            if find_spec("mcp") is None:
                for link in self.active:
                    link.state, link.problem = "failed", "未安装 mcp 依赖"
                    link.settled.set()
                return
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                self._thread = Thread(target=self._loop.run_forever, name="mcp", daemon=True)
                self._thread.start()
            now = monotonic()
            for link in self.active:
                if link.state == "idle" or (link.state == "failed" and now >= link.retry_at):
                    # 只有第一次连接值得让用户等。断线重连期间照常对话。
                    link.patience = now + GRACE_SECONDS if link.state == "idle" else 0
                    link.state = "connecting"
                    link.settled.clear()
                    self._loop.call_soon_threadsafe(self._spawn, link)

    def tools(
        self, check: Callable[[], None] = lambda: None, *, unready: list[Link] | None = None
    ) -> list[ExternalTool]:
        """同时取得可调用的工具和暂未就绪的连接，避免二次读取时漏掉刚就绪的服务。"""
        if self._closed or self._paused:
            return []
        self.start()
        for link in self.active:
            while monotonic() < link.patience and not link.settled.wait(0.05):
                check()
        with self._lock:
            if self._closed or self._paused:
                return []
            if unready is not None:
                unready.extend(link for link in self.active if link.state != "ready" or not link.tools)
            return self._listed_tools()

    def _listed_tools(self) -> list[ExternalTool]:
        """调用方持锁。初次加载和本轮补入工具使用相同的声明预算。"""
        kept, total = [], 0
        for tool in (t for link in self.active if link.state == "ready" for t in link.tools):
            total += tool.cost
            if total > MAX_DEFINITION_TOKENS:
                if self._over_budget != tool.alias:
                    self._over_budget = tool.alias
                    logger.warning("[MCP] 工具声明过长，从 %s 起不再提供，请精简白名单", tool.alias)
                break
            kept.append(tool)
        return kept

    def is_active(self, link: Link) -> bool:
        with self._lock:
            return not self._closed and not self._paused and link in self.links and link.config.enabled

    def wait_for_tools(self, link: Link, check: Callable[[], None]) -> list[ExternalTool]:
        """只等待本轮选中的原连接。关停、换连接和取消对话均可中断等待。"""
        deadline = monotonic() + link.config.timeout
        while not link.settled.wait(0.05):
            check()
            if monotonic() >= deadline:
                return []
        check()
        with self._lock:
            if self._closed or self._paused or link not in self.links:
                return []
            return [t for t in self._listed_tools() if t.server == link.name]

    def _authorized_link(self, tool: ExternalTool) -> Link | None:
        # 只认当前连接实际发放的对象。重连后同名、同参数的声明也不能沿用旧授权。
        if self._closed or self._paused:
            return None
        for link in self.links:
            if link.name == tool.server and link.config.enabled and link.state == "ready":
                if link.client is not None and any(t is tool for t in link.tools):
                    return link
        return None

    def is_current(self, tool: ExternalTool) -> bool:
        with self._lock:
            return self._authorized_link(tool) is not None

    async def _invoke(self, tool: ExternalTool, args: dict):
        # 工具调用排队期间也可能关掉开关。在事件循环里、交给 SDK 前再次核对。
        with self._lock:
            link = self._authorized_link(tool)
            if link is None:
                return None
            client = link.client
        return await client.call_tool(tool.name, args, read_timeout_seconds=link.config.timeout)

    def call(self, tool: ExternalTool, args: dict, check: Callable[[], None]) -> ToolResult:
        from mcp.shared.exceptions import (
            ConnectionClosedError,
            MCPError,
            RequestTimeoutError,
            SessionNotFoundError,
        )

        check()
        with self._lock:
            link = self._authorized_link(tool)
            if link is None or self._loop is None:
                return self._unavailable(tool, "外部工具已关闭或连接已变更，未发出请求")
            if remaining := self.retry_after(tool.server):
                return RateLimit(remaining).result(tool.server)
            future = asyncio.run_coroutine_threadsafe(self._invoke(tool, args), self._loop)
            link.pending[future] = tool

        # 比服务超时略长，后台循环意外停住时也不会一直占用本轮对话。
        deadline = monotonic() + link.config.timeout + 5
        stopped = "外部工具已关闭或连接已变更，本次调用已停止"
        try:
            while not future.done():
                wait([future], 0.1)
                check()
                if monotonic() > deadline:
                    return self._unavailable(tool, "外部服务响应超时")
            if not self.is_current(tool):
                return self._unavailable(tool, stopped)
            response = future.result()
            if response is None:
                return self._unavailable(tool, stopped)
            result = to_result(tool.server, response)
            if isinstance(result.details, RateLimit):
                with self._lock:
                    until = monotonic() + result.details.seconds
                    self._limited_until[tool.server] = max(
                        until, self._limited_until.get(tool.server, 0)
                    )
            return result
        except CancelledError:
            return self._unavailable(tool, stopped)
        except (ConnectionClosedError, SessionNotFoundError):
            self._drop(link)
            return self._unavailable(tool, "外部服务已断开")
        except RequestTimeoutError:
            return self._unavailable(tool, "外部服务响应超时")
        except InterruptedError:
            raise
        except MCPError as exc:
            # 参数错误由服务说明，模型可据此改正。
            return ToolResult.from_payload(
                {"error": "外部服务拒绝了这次调用", "text": exc.message[:300]}
            )
        except Exception as exc:
            logger.warning("[MCP] %s 调用出错（%s）", tool.alias, type(exc).__name__)
            return self._unavailable(tool, "外部服务返回了无法处理的结果")
        finally:
            future.cancel()
            with self._lock:
                link.pending.pop(future, None)

    @staticmethod
    def _unavailable(tool: ExternalTool, reason: str) -> ToolResult:
        return ToolResult.from_payload(
            {"status": "unavailable", "source": tool.server, "reason": reason}
        )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            for link in self.links:
                link.revoke(all_tools=True)
                link.settled.set()
            loop, thread = self._loop, self._thread
        if loop is None:
            return
        wait([asyncio.run_coroutine_threadsafe(self._shutdown(), loop)], CLOSE_SECONDS + 1)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(1)
        if not thread.is_alive():
            loop.close()

    # 以下都在后台循环里运行。

    def _spawn(self, link: Link) -> None:
        if self._closed or self._paused or link not in self.links:
            link.settled.set()
            return
        link.stop = asyncio.Event()
        link.task = asyncio.get_running_loop().create_task(self._serve(link))

    def _drop(self, link: Link) -> None:
        with self._lock:
            if not self._closed and link in self.links and link.stop is not None:
                self._loop.call_soon_threadsafe(link.stop.set)

    @staticmethod
    def _end(link: Link) -> None:
        if link.client is not None:
            link.stop.set()
        elif link.task:
            link.task.cancel()

    async def _shutdown(self) -> None:
        links = [*self.links, *self._retired]
        tasks = [link.task for link in links if link.task and not link.task.done()]
        for link in links:
            self._end(link)
        if tasks:
            await asyncio.wait(tasks, timeout=CLOSE_SECONDS)

    async def _serve(self, link: Link) -> None:
        """连接的建立和关闭必须在同一个任务里，所以由它一直持有到断开。"""
        problem = "外部服务已断开"
        try:
            async with asyncio.timeout(CONNECT_SECONDS) as limit:
                async with self._connect(link) as client:
                    listed, cursor = [], None
                    for _ in range(MAX_PAGES):
                        page = await client.list_tools(cursor=cursor)
                        listed.extend(page.tools)
                        if not (cursor := page.next_cursor):
                            break
                    limit.reschedule(None)
                    with self._lock:
                        if self._closed or self._paused or link not in self.links:
                            return
                        link.offered = listed
                        link.tools = []
                        link.update_tools()
                        link.client, link.state, link.problem = client, "ready", ""
                    for name, reason in link.refused.items():
                        logger.warning("[MCP] 未启用 %s 的 %s：%s", link.name, name, reason)
                    link.settled.set()
                    logger.info("[MCP] 已连接 %s，启用 %d 个工具", link.name, len(link.tools))
                    await link.stop.wait()
        except ValueError as exc:
            # 只有缺少环境变量会走到这里，消息里只有变量名。
            problem = str(exc) if str(exc).startswith("环境变量") else _describe(exc)
        except Exception as exc:
            problem = _describe(exc)
        finally:
            with self._lock:
                link.client = None
                link.state, link.problem = "failed", problem
                link.retry_at = monotonic() + RETRY_SECONDS
                link.revoke(all_tools=True)
                link.settled.set()
            if not self._closed and link in self.links:
                logger.warning("[MCP] %s：%s", link.name, problem)

    def _open(self, link: Link):
        from contextlib import asynccontextmanager

        from mcp import Client, StdioServerParameters
        from mcp.client.stdio import stdio_client
        from mcp.client.streamable_http import streamable_http_client
        from mcp.shared._httpx_utils import create_mcp_http_client

        config = link.config

        @asynccontextmanager
        async def local():
            # 子进程只继承 SDK 选出的安全变量，也不在项目目录启动，读不到这里的 .env。
            home = self._workdir / link.name
            home.mkdir(parents=True, exist_ok=True)
            command = expand(config.command)
            env = {k: expand(v) for k, v in config.env.items()}
            if Path(command).stem.lower() == "uvx":
                # SDK 不传递虚拟环境变量。避免 uvx 意外选中系统自带的旧 Python。
                env.setdefault("UV_PYTHON", sys.executable)
            params = StdioServerParameters(
                command=command,
                args=[expand(a) for a in config.args],
                env=env,
                cwd=home,
            )
            with open(os.devnull, "w") as silent:
                async with Client(
                    stdio_client(params, errlog=silent), validate_tool_results=False
                ) as client:
                    yield client

        @asynccontextmanager
        async def remote():
            # 请求日志会写出完整地址，而有些服务把密钥放在地址里。
            logging.getLogger("httpx2").setLevel(logging.WARNING)
            headers = {k: expand(v) for k, v in config.headers.items()}
            async with create_mcp_http_client(headers=headers) as http:
                transport = streamable_http_client(
                    expand(config.url), http_client=http, keep_open_on_network_error=True
                )
                async with Client(transport, validate_tool_results=False) as client:
                    yield client

        return remote() if config.url else local()
