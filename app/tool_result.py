"""工具返回给模型的内容和仅供本机使用的结果。"""

import json
from dataclasses import dataclass, field
from typing import NamedTuple

from app.events import Preview


@dataclass(frozen=True, slots=True)
class PlanRequest:
    """主模型重新选择一步操作。只包含可选工具名，不携带执行参数或权限。"""

    names: tuple[str, ...]
    today: str
    instruction: str


class Revision(NamedTuple):
    correction: str
    fallback: str
    lookup: dict | None = None
    plan: PlanRequest | None = None


@dataclass(frozen=True, slots=True)
class Source:
    """本轮已授权的原文片段或列表字段，与显示链接一起取自同一条记录。"""

    url: str
    title: str
    fields: tuple[str, ...] = field(repr=False)
    body: str = field(default="", repr=False)
    code: str = ""

    def supports(self, quote: str) -> bool:
        return bool(quote.strip()) and any(quote in value for value in (*self.fields, self.body))


@dataclass(frozen=True, slots=True)
class ToolResult:
    """模型只可见 content 或工具主动提供的精简版本，详情和预览留在本机。"""

    content: str = field(repr=False)
    status: str = "ok"
    details: object | None = field(default=None, repr=False)
    local_reply: str | None = field(default=None, repr=False)

    source: Source | None = field(default=None, repr=False)
    committed: bool = False
    # 仅供补救流程使用。必要查询失败时直接说明原因，不让模型反复尝试同一操作。
    recovery_error: str | None = field(default=None, repr=False)

    item_count: int | None = None
    preview: Preview | None = field(default=None, repr=False)
    # 依次降低明细粒度。保留完整结果，不能将 details 或本地 UI 数据当作摘要。
    compact: tuple[str, ...] = field(default=(), repr=False)
    # 一次检索可返回不同页面，引用必须配对到本次实际提供的片段。
    references: tuple[Source, ...] = field(default=(), repr=False)

    def __post_init__(self):
        if self.committed and not self.local_reply:
            raise ValueError("已提交的操作需要本机回执")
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
    def from_payload(
        cls,
        payload: dict,
        *,
        details: object | None = None,
        source: Source | None = None,
        recovery_error: str | None = None,
        item_count: int | None = None,
        preview: Preview | None = None,
        compact: tuple[dict, ...] = (),
        references: tuple[Source, ...] = (),
    ) -> "ToolResult":
        """只序列化明确提供的公开数据，保留原有工具的 JSON 格式。"""
        if not isinstance(payload, dict):
            raise TypeError("工具处理函数应返回 ToolResult 或字典")
        status = "error" if "error" in payload else payload.get("status", "ok")
        return cls(
            content=json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            status=status,
            details=details,
            source=source,
            references=references,
            recovery_error=recovery_error,
            item_count=item_count,
            preview=preview,
            compact=tuple(
                json.dumps(view, ensure_ascii=False, separators=(",", ":")) for view in compact
            ),
        )

    @classmethod
    def local(
        cls,
        reply: str,
        *,
        status: str = "displayed_locally",
        details: object | None = None,
        committed: bool = False,
    ) -> "ToolResult":
        """本机回执或展示。对外只保留操作状态。"""
        return cls(
            content=json.dumps({"status": status}, separators=(",", ":")),
            status=status,
            details=details,
            local_reply=reply,
            committed=committed,
        )


@dataclass(frozen=True, slots=True)
class Execution:
    """只在一次提问内存活。审阅器只接收公开结果，不序列化本机细节。"""

    call_id: str
    name: str
    result: ToolResult = field(repr=False)
    cached: bool = False


def evidence_views(records: list[Execution]) -> dict[int, tuple[str, ...]]:
    """只把公开的结果版本按证据原序传给规划和核验请求。"""
    return {
        i: (e.result.content, *e.result.compact) for i, e in enumerate(records) if e.result.compact
    }
