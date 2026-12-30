"""本轮候选组件和只读引用。模型决定展示方式，组件数据只取自已执行的工具。"""

import json
import unicodedata

from app.campus.szu.sports.evidence import venue_overview, venue_previews
from app.campus.szu.sports.models import clocks
from app.core.budget import request_cost
from app.runtime.events import (
    DisplayBlock,
    Presentation,
    ShuttlePreview,
    TaskPreview,
)
from app.runtime.review.protocol import LayoutChoice
from app.tools.result import Execution


def with_overview(messages, records: list[Execution], schemas, budget):
    """给主模型补充跨场馆视图，不替换调用记录，也不牺牲历史和原始证据预算。"""
    overview = venue_overview(records)
    if not overview:
        return messages
    # 只改发给模型的消息副本。按本轮调用顺序定位，不把可能复用的 call_id 当主键。
    last = max(i for i, m in enumerate(messages) if m["role"] == "user")
    indices = [i for i in range(last + 1, len(messages)) if messages[i]["role"] == "tool"]
    if len(indices) != len(records):
        return messages
    ref = max(row["ref"] for row in overview["items"])
    i = indices[ref - 1]
    original = messages[i]
    if original["tool_call_id"] != records[ref - 1].call_id:
        return messages
    data = json.loads(original["content"])
    data["venue_overview"] = overview
    augmented = {**original, "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}
    merged = [*messages[:i], augmented, *messages[i + 1 :]]
    if request_cost(merged, schemas) > budget.available:
        return messages
    return merged


def _selected_time(slots, selected: str) -> str | None:
    """只匹配可约的完整场次，保留校方返回的原始时间格式。"""
    try:
        requested = clocks(selected.replace("–", "-").replace("—", "-"))
        return next(
            (s.time for s in slots if s.state == "可预约" and clocks(s.time) == requested),
            None,
        )
    except ValueError:
        return None


def _questions(values: list[str]) -> tuple[str, ...]:
    # 追问仅填入编辑框。禁止本地命令、换行和不可见控制符，也不从长句中截取半个意图。
    result = []
    for raw in values:
        value = raw.strip()
        if (
            not value
            or len(value) > 40
            or unicodedata.normalize("NFKC", value).startswith("/")
            or not value.isprintable()
            or value in result
        ):
            continue
        result.append(value)
        if len(result) == 3:
            break
    return tuple(result)


class DisplayOptions:
    """界面不能通过任意工具名、旧调用编号或模型虚构的字段造出可操作的卡片。"""

    def __init__(self, records: list[Execution]):
        self.sports = venue_previews(records)
        self.choices = {
            "slots": self.sports,
            "dates": {i: p for i, p in self.sports.items() if p.dates},
            "compare": self.sports if len(self.sports) > 1 else {},
            "tasks": {},
            "shuttle": {},
        }
        # 待办只使用最近清单，防止变更前的版本仍出现完成按钮。小巴只展示最近的位置。
        for ref, record in enumerate(records, 1):
            if record.cached:
                continue
            if record.name in {
                "list_tasks",
                "propose_tasks",
                "save_task",
                "delete_tasks",
                "resolve_task_target",
                "reopen_task_draft",
            }:
                self.choices["tasks"].clear()
            if record.name == "get_shuttle_location":
                self.choices["shuttle"].clear()
            if record.result.status != "ok":
                continue
            p = record.result.preview
            if record.name == "list_tasks" and isinstance(p, TaskPreview) and p.items:
                self.choices["tasks"][ref] = p
            elif record.name == "get_shuttle_location" and isinstance(p, ShuttlePreview):
                self.choices["shuttle"][ref] = p

    @property
    def allowed(self):
        return {kind: list(options) for kind, options in self.choices.items() if options}

    def resolve(self, choice: LayoutChoice | None) -> Presentation | None:
        if choice is None:
            return self.default()
        blocks = []
        used = set()
        for item in choice.blocks:
            options = self.choices[item.kind]
            refs = list(dict.fromkeys(item.refs))
            if not all(ref in options and ref not in used for ref in refs):
                continue
            if item.kind == "compare":
                if len(refs) < 2:
                    continue
            elif len(refs) != 1:
                continue
            selected = None
            if item.kind == "slots" and item.selected_time:
                selected = _selected_time(options[refs[0]].slots, item.selected_time)
            blocks.append(DisplayBlock(item.kind, tuple(options[i] for i in refs), selected))
            used.update(refs)
        if choice.blocks and not blocks:
            return self.default()
        return Presentation(tuple(blocks), _questions(choice.followups))

    def default(self):
        """只有模型未提供可用布局才需要兼容视图。空数组是模型主动选择纯文字。"""
        if not self.sports:
            return None
        previews = tuple(sorted(self.sports.values(), key=lambda p: p.availability != "available"))
        blocks = [DisplayBlock("compare" if len(previews) > 1 else "slots", previews)]
        for kind in ("tasks", "shuttle"):
            blocks.extend(DisplayBlock(kind, (p,)) for p in self.choices[kind].values())
        return Presentation(tuple(blocks))
