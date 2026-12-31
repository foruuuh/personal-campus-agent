"""工具返回给模型的内容和仅供本机使用的结果。"""

import json
from dataclasses import dataclass, field

from app.runtime.events import Preview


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
    operation_id: str = ""
    item_count: int | None = None
    preview: Preview | None = field(default=None, repr=False)
    # 依次降低明细粒度。保留完整结果，不能将 details 或本地 UI 数据当作摘要。
    compact: tuple[str, ...] = field(default=(), repr=False)
    # 一次检索可返回不同页面，引用必须配对到本次实际提供的片段。
    references: tuple[Source, ...] = field(default=(), repr=False)
    # 公文列表按行保留本轮实际共享的字段。与办事指南的页面编号分开解析。
    notice_rows: tuple[Source, ...] = field(default=(), repr=False)

    def __post_init__(self):
        if self.committed and not self.local_reply:
            raise ValueError("已提交的操作需要本机回执")
        if not isinstance(self.content, str):
            raise TypeError("模型可见内容必须是文本")
        if not isinstance(self.status, str) or not self.status.strip():
            raise ValueError("工具状态必须是非空文本")
        if self.local_reply is not None and not self.local_reply.strip():
            raise ValueError("本机回执不能为空")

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
        item_count: int | None = None,
        preview: Preview | None = None,
        compact: tuple[dict, ...] = (),
        references: tuple[Source, ...] = (),
        notice_rows: tuple[Source, ...] = (),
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
            notice_rows=notice_rows,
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
        operation_id: str = "",
    ) -> "ToolResult":
        """本机回执或展示。对外只保留操作状态。"""
        return cls(
            content=json.dumps({"status": status}, separators=(",", ":")),
            status=status,
            details=details,
            local_reply=reply,
            committed=committed,
            operation_id=operation_id,
        )


@dataclass(frozen=True, slots=True)
class Execution:
    """只在一次提问内存活。审阅器只接收公开结果，不序列化本机细节。"""

    call_id: str
    name: str
    result: ToolResult = field(repr=False)
    cached: bool = False
    operation_id: str = ""


def evidence_views(records: list[Execution]) -> dict[int, tuple[str, ...]]:
    """只把公开的结果版本按证据原序传给规划和核验请求。"""
    return {
        i: (e.result.content, *e.result.compact) for i, e in enumerate(records) if e.result.compact
    }
