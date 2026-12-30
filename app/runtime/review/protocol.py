"""只读核验请求的输出契约。"""

from datetime import date
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.runtime.events import BlockKind

type Operation = Literal["none", "not_requested", "clarify", "unavailable", "preview", "completed"]


class Citation(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    ref: Annotated[int, Field(ge=1)] | Annotated[str, Field(min_length=1, max_length=100)]
    quote: str = Field(min_length=1, max_length=1024)


class GuideDraft(BaseModel):
    """纯指南修订稿。每个要点单独核对，原始 JSON 不进入会话。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    points: list[Annotated[str, Field(min_length=1, pattern=r"^[^\r\n]+$")]] = Field(min_length=1)


class DateComparison(BaseModel):
    """模型提取语义和两边的公历日期，程序只核对关系本身。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    left: date
    right: date
    claim: Literal["same", "different", "before", "after"]

    def consistent(self) -> bool:
        return {
            "same": self.left == self.right,
            "different": self.left != self.right,
            "before": self.left < self.right,
            "after": self.left > self.right,
        }[self.claim]


class BlockChoice(BaseModel):
    """选择组件和证据序号。没有执行函数、跳转地址、价格等参数。"""

    model_config = ConfigDict(strict=True, extra="forbid")
    kind: BlockKind
    refs: list[Annotated[int, Field(gt=0)]] = Field(min_length=1)
    selected_time: str | None = None


class LayoutChoice(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    blocks: list[BlockChoice]
    followups: list[str] = Field(default_factory=list)


class Verdict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    verdict: Literal[
        "ok",
        "notice",
        "missing_notice",
        "guide",
        "missing_guide",
        "action",
        "booking",
        "incomplete",
        "conflict",
        "memory",
    ]
    operation: Operation | None = None
    information_lines: list[Annotated[int, Field(ge=1)]] | None = Field(
        default=None, max_length=256
    )
    date_comparison: DateComparison | None = None
    lookup_position: int | None = Field(default=None, ge=1)
    lookup_guide: str | None = Field(default=None, max_length=200)
    # 疑点是可选的定位提示。数量受核验响应的 token 预算控制，不让第七个疑点作废整份判定。
    unsupported: list[str] = Field(default_factory=list)
    guide_pages: list[Annotated[str, Field(min_length=1, max_length=12)]] = Field(
        default_factory=list, max_length=5
    )
    lookup_tasks: bool = False
    booking_request: Literal["book", "cancel", "none"] = "none"
    lookup_booking_day: date | None = None
    citations: list[Citation] = Field(default_factory=list, max_length=64)
    presentation: LayoutChoice | None = None

    @field_validator("presentation", mode="wrap")
    @classmethod
    def optional_layout(cls, value, handler):
        # 展示建议出错只丢弃布局，操作声明和引文仍按严格契约校验。
        try:
            return handler(value)
        except ValidationError:
            return None


def review_contract() -> str:
    """由同一个 Pydantic 契约生成字段清单，避免提示与实际解析器不一致。"""
    schema = Verdict.model_json_schema()
    verdicts = schema["properties"]["verdict"]["enum"]
    return (
        "\n只输出一个 JSON 对象，必填 verdict、operation。"
        + "verdict 只允许 "
        + "、".join(verdicts)
        + "。operation 只允许 "
        + "、".join(get_args(Operation.__value__))
        + "。允许的字段仅有 "
        + "、".join(schema["properties"])
        + "。无关可选字段直接省略，不写分析或其他键。"
        + "citations 每个来源优先选一条最关键短引文，只含 ref 和 quote，避免整段复制。"
        + "information_lines 若提供，必须是正整数数组。"
    )
