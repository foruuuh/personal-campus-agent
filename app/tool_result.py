"""工具返回给模型的内容和仅供本机使用的结果。"""

import json
from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class ToolResult:
    """只有 content 可以回传模型。其余字段供本轮运行逻辑或本机界面使用。"""

    content: str = field(repr=False)
    status: str = "ok"
    details: object | None = field(default=None, repr=False)
    local_reply: str | None = field(default=None, repr=False)

    def __post_init__(self):
        if not isinstance(self.content, str):
            raise TypeError("模型可见内容必须是文本")
        if not isinstance(self.status, str) or not self.status.strip():
            raise ValueError("工具状态必须是非空文本")
        if self.local_reply is not None and not self.local_reply.strip():
            raise ValueError("本机终止需要提供回复")

    @property
    def terminate(self) -> bool:
        """本机已有最终答复时立即结束，连同批剩余的调用也不再执行。"""
        return self.local_reply is not None

    @property
    def is_error(self) -> bool:
        return self.status in ("error", "invalid", "failed", "unavailable")

    @classmethod
    def from_payload(cls, payload: dict, *, details: object | None = None) -> "ToolResult":
        """只序列化明确提供的公开数据，保留原有工具的 JSON 格式。"""
        if not isinstance(payload, dict):
            raise TypeError("工具处理函数应返回 ToolResult 或字典")
        status = "error" if "error" in payload else payload.get("status", "ok")
        return cls(
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            status=status,
            details=details,
        )

    @classmethod
    def local(
        cls, reply: str, *, status: str = "displayed_locally", details: object | None = None
    ) -> "ToolResult":
        """本机回执或展示。对外只保留操作状态。"""
        return cls(
            content=json.dumps({"status": status}, separators=(",", ":")),
            status=status,
            details=details,
            local_reply=reply,
        )
