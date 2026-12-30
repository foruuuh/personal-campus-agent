"""输出协议。普通解释可以直出，回执始终由本机组装，未声明的草稿走保守路径。"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import NamedTuple

from app.runtime.view_snapshot import parse_markdown


CHAT = "[[chat]]"
DONE = "[[done]]"
INFO = "[[info]]"
OUTPUT_GUIDE = (
    "\n把用户的各项要求逐一处理。写操作的结果由本机另行显示，"
    "不要代写回执（包括“记下了”）、重复变更或重试用户拒绝的操作。继续完成独立的查询。"
    "无需查证的普通闲聊、写作或通用知识解释以 [[chat]] 开头，紧接正文。"
    "涉及真实操作、个人记录或学校资料的回答直接写正文，不加这个标记。"
)
RECEIPT_GUIDE = (
    "\n本轮已有本机回执。若所有目标都已处理且没有其他内容要回答，仅输出 [[done]]。"
    "若另有独立的信息需求，以 [[info]] 开头，只回答该需求，每个要点独立成行。"
)


@dataclass(frozen=True, slots=True)
class ApprovedBody:
    """仅含已核实的草稿片段，或由本轮工具直接呈现的事实。"""

    text: str

    @classmethod
    def select(cls, draft: str, selected: list[int]) -> "ApprovedBody | None":
        lines = draft.splitlines()
        keep = set(selected)
        if not keep.issubset(range(1, len(lines) + 1)):
            return None
        # 表格、代码块不能只取部分行，否则会改变序号或丢失表头、单位及限定条件。
        for node in parse_markdown(draft).children:
            if node.type in ("table", "fence", "code_block") and node.map:
                rows = set(range(node.map[0] + 1, node.map[1] + 1))
                if rows & keep and not rows <= keep:
                    return None
        return cls(
            "\n".join(
                line for i, line in enumerate(lines, 1) if i in keep or not line.strip()
            ).strip()
        )


class Revision(NamedTuple):
    correction: str
    fallback: str
    lookup: dict | None = None
    scope: frozenset[str] | None = None
    unsupported: tuple[str, ...] = ()
    synthesis: str = ""
    verified_alternative: ApprovedBody | None = None


@dataclass(slots=True)
class OutputPolicy:
    review: Callable[[str], Revision | ApprovedBody | None] | None = None
    # 只在完全没有工具记录、无待核实的历史证据时允许普通解释走直出通道。
    allow_chat: bool = False
    brief: Callable[[], str] | None = None
    enrich: Callable | None = None
    # 即使不再带工具定义仍放不下时，只允许返回可直接展示的本轮事实。
    on_overflow: Callable[[], ApprovedBody | None] | None = None

    def direct(self, has_tools: bool) -> bool:
        return self.allow_chat and not has_tools


class Preview:
    """标记可能横跨多个 SSE 分片。只缓冲协议头，其他草稿等待核验。"""

    def __init__(self, emit: Callable[[str], None]):
        self.emit = emit
        self.pending = ""
        self.visible = False
        self.buffered = False

    def __call__(self, delta: str):
        if not delta:
            if self.visible:
                self.emit("")
            self.visible = self.buffered = False
            self.pending = ""
        elif self.visible:
            self.emit(delta)
        elif not self.buffered:
            self.pending = (self.pending + delta).lstrip()
            if self.pending.startswith(CHAT):
                text = self.pending[len(CHAT) :].lstrip()
                if text:
                    self.visible = True
                    self.emit(text)
            elif not CHAT.startswith(self.pending):
                self.buffered = True
                self.pending = ""
