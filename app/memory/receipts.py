"""保存反馈来自本轮实际操作，不引用预览值或未授权的旧资料。"""

import json
from dataclasses import dataclass
from typing import Literal

from app.db.models import EDUCATION_LABELS
from app.runtime.events import Receipt

LABELS = {
    "name": "称呼",
    "university": "学校",
    "college": "学院",
    "major": "专业",
    "education_level": "学历阶段",
    "grade": "年级",
    "research_direction": "研究方向",
    "study_end": "最晚结束时间",
    "focus_minutes": "专注分钟数",
    "break_minutes": "休息分钟数",
}


def preview_fields(values: dict) -> str:
    # 引号和转义让昵称中的换行等字符无法伪造确认提示。
    if values.get("education_level") is not None:
        values = {**values, "education_level": EDUCATION_LABELS[values["education_level"]]}
    return "、".join(
        f"{LABELS[key]} {json.dumps(value, ensure_ascii=False) if value is not None else '未设置'}"
        for key, value in values.items()
    )


WriteStatus = Literal["saved", "unchanged", "cancelled", "failed"]


@dataclass(frozen=True)
class WriteReceipt:
    label: str
    status: WriteStatus
    fields: tuple[str, ...] = ()

    def text(self) -> str:
        detail = f"（{'、'.join(self.fields)}）" if self.fields else ""
        return {
            "saved": f"本机已保存{self.label}{detail}。",
            "unchanged": f"{self.label}无变化，无需重复保存。",
            "cancelled": f"已取消保存{self.label}。",
            "failed": f"{self.label}保存失败，请用本地命令核对。",
        }[self.status]


@dataclass(frozen=True)
class MemoryResult:
    """本轮最终结果快照。仅包含状态和字段标签，不携带旧值、证据或授权内容。"""

    receipts: tuple[WriteReceipt, ...] = ()
    skipped: str = ""
    pending: tuple[str, ...] = ()

    @property
    def write_summary(self) -> str:
        return "".join(receipt.text() for receipt in self.receipts) + self.skipped

    def reply(self, answer: str, *, statement_only: bool) -> str:
        summary = self.write_summary
        if self.pending:
            fields = "、".join(self.pending)
            summary += f"这次没有修改{fields}。这部分你希望长期保留哪个值？"
        if not summary:
            return answer
        if statement_only or not answer.strip():
            return summary
        return f"{answer.rstrip()}\n\n{summary}"


def learning_receipt(
    interaction: str, *, saved: int, review: int, pending: int, claimed: bool = False
) -> Receipt | None:
    """同一原始提问最多发布一次后台结果，提议不能被计为已保存。"""
    parts = []
    if saved:
        parts.append(f"本机已自动保存 {saved} 项记忆。")
    if review:
        parts.append(f"「资料建议」新增 {review} 项待审核。")
    if pending:
        parts.append(f"「经历与事实」新增 {pending} 项待审核。")
    if not parts:
        if claimed:
            return Receipt(
                interaction, "memory.background", "unchanged", "本轮没有写入新的长期记忆。", False
            )
        return None
    return Receipt(
        interaction,
        "memory.background",
        "saved" if saved else "pending",
        "".join(parts),
        bool(saved),
    )
