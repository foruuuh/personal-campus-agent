"""读取本机的 mcp.json。没有这个文件，或服务没有写 enabled，都视为关闭。"""

import json
import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from app.core.budget import BASE_DIR

CONFIG_PATH = BASE_DIR / "mcp.json"
EXAMPLE_PATH = BASE_DIR / "mcp.example.json"
# 工具名写成 mcp_服务名_工具名。服务名不含下划线，才能无歧义地拆回来。
_SERVER = re.compile(r"[a-z][a-z0-9-]{0,19}")
_VARIABLE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_LOOPBACK = {"localhost", "127.0.0.1", "::1"}


class Feature(BaseModel):
    """一组可单独开关的工具，例如会往本机写缓存的全文阅读。"""

    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    title: str = Field(min_length=1, max_length=20)
    hint: str = Field(default="", max_length=40)
    enabled: bool = False
    tools: list[str] = Field(default_factory=list)
    trusted_tools: list[str] = Field(default_factory=list)


class ServerConfig(BaseModel):
    # 报错时不带原值，避免地址和请求头里的密钥进入日志。
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    enabled: bool = False
    # 界面上的名称，不填则显示服务名。
    title: str = Field(default="", max_length=20)
    summary: str = Field(default="", max_length=40)
    command: str = ""
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    url: str = ""
    headers: dict[str, str] = Field(default_factory=dict)
    # 白名单。只放行服务声明为只读的工具，其余即使写在这里也不会启用。
    tools: list[str] = Field(default_factory=list)
    # 没有声明只读、但用户确认过可以直接调用的工具，例如只写本地缓存的下载。
    trusted_tools: list[str] = Field(default_factory=list)
    features: list[Feature] = Field(default_factory=list, max_length=6)
    timeout: float = Field(default=30, gt=0, le=120)

    @model_validator(mode="after")
    def check_target(self):
        if bool(self.command) == bool(self.url):
            raise ValueError("command 和 url 必须且只能填一个")
        if self.url:
            parts = urlsplit(self.url)
            if parts.scheme != "https" and not (
                parts.scheme == "http" and parts.hostname in _LOOPBACK
            ):
                raise ValueError("url 必须使用 https，本机服务除外")
        return self

    def allowed(self, kind: str) -> list[str]:
        """白名单与已开启的可选功能合在一起。kind 为 tools 或 trusted_tools。"""
        extra = [name for f in self.features if f.enabled for name in getattr(f, kind)]
        return [*getattr(self, kind), *extra]


def expand(value: str) -> str:
    """把 ${NAME} 换成环境变量。只在连接时展开，密钥不会留在配置对象里。"""

    def read(match):
        if (found := os.environ.get(match[1])) is None:
            raise ValueError(f"环境变量 {match[1]} 未设置")
        return found

    return _VARIABLE.sub(read, value)


def load_config(path: Path | None = None) -> tuple[dict[str, ServerConfig], dict[str, str]]:
    """返回可用的服务和各项配置问题。一个服务写错不影响其他服务。"""
    path = path or CONFIG_PATH
    try:
        servers = json.loads(path.read_text("utf-8"))["mcpServers"]
        if not isinstance(servers, dict):
            raise TypeError
    except FileNotFoundError:
        return {}, {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}, {path.name: "无法读取，应为含有 mcpServers 的 JSON"}
    found, problems = {}, {}
    for name, raw in servers.items():
        if not _SERVER.fullmatch(name):
            problems[name] = "服务名只能用小写字母、数字和连字符，以字母开头，最长 20 位"
            continue
        try:
            found[name] = ServerConfig.model_validate(raw)
        except ValidationError as exc:
            problems[name] = "；".join(
                f"{'.'.join(map(str, e['loc'])) or '配置'}：{e['msg'].removeprefix('Value error, ')}"
                for e in exc.errors(include_input=False, include_url=False, include_context=False)
            )
    return found, problems


def available_servers() -> tuple[dict[str, ServerConfig], dict[str, str]]:
    """还没有 mcp.json 时列出样例里的服务供用户开启，样例本身永远不会直接生效。"""
    if CONFIG_PATH.exists():
        return load_config(CONFIG_PATH)
    if not EXAMPLE_PATH.exists():
        return {}, {}
    found, _ = load_config(EXAMPLE_PATH)
    return {name: c.model_copy(update={"enabled": False}) for name, c in found.items()}, {}


def save_enabled(name: str, enabled: bool, feature: int | None = None) -> None:
    """只改一个服务或其中一项可选功能的开关，其余内容原样保留。首次开启时由样例生成 mcp.json。"""
    source = CONFIG_PATH if CONFIG_PATH.exists() else EXAMPLE_PATH
    data = json.loads(source.read_text("utf-8"))
    target = data["mcpServers"][name]
    (target if feature is None else target["features"][feature])["enabled"] = enabled
    # 先写临时文件再替换，中途失败不会损坏原配置。临时文件默认只有本人可读。
    handle, temporary = tempfile.mkstemp(dir=CONFIG_PATH.parent, prefix="mcp.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temporary, CONFIG_PATH)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
