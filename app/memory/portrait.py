"""主助手只读取已有的核心记忆或按需检索画像。"""

import json
import logging

from app.core.budget import estimate, request_cost
from app.db.portrait import CATEGORIES, SCENES, STYLES
from app.memory.receipts import LABELS
from app.memory.retrieval import retrieve

logger = logging.getLogger("campus.trace")


def _eligible(turn):
    """画像索引和实际内容使用同一份权限、作用域和版本快照。"""
    memory = turn.memory
    if not turn.can_personalize or not memory.long_term or not turn.permissions.current():
        return []
    eligible = memory.long_term.candidates(memory.scope.topic_id, turn.epoch)
    active = memory.long_term.core_fields(turn.today, turn.epoch)
    return [i for i in eligible if i.kind != "claim" or i.slot in active]


def memory_rows(turn, query, plan, budget):
    return _rows(turn, query, plan, budget, _eligible(turn))


def _rows(turn, query, plan, budget, eligible):
    entries = retrieve(eligible, query, plan, exclude=turn.recall_exclusions())
    data, notes = [], []
    for item in entries:
        name = LABELS[item.slot] if item.kind == "claim" else CATEGORIES[item.category]
        row = {
            "类别": name,
            "参考": item.value,
            "场景": SCENES.get(item.scene, "通用"),
            "依据": "推断" if item.basis == "inferred" else "本人提供",
        }
        size = estimate(row) + 4
        if size > budget:
            continue
        data.append(row)
        budget -= size
        if item.access == "ask":
            notes.append(f"{name} · {item.value}")
    if not data:
        return []
    if notes:
        prompt = "将向模型发送以下画像，仅限本轮，不含来源原话。\n" + "\n".join(notes)
        if not turn.permissions.approve("portrait.read", prompt):
            turn.decline_portrait()
            return []
        turn.use_local_data()
    if not turn.permissions.current():
        turn.decline_portrait()
        return []
    turn.tools.hide_details()
    logger.info("[Portrait] 本轮选中 %d 项", len(data))
    return data


def _catalog(turn, eligible):
    """只提示有哪些维度可查。兴趣、习惯的具体内容由模型按本次任务决定是否读取。"""
    if not (
        turn.memory.personal_mode
        and turn.memory.allow_context
        and turn.use_history
        and turn.tools.is_available("search_memories")
    ):
        return ""
    fields = {
        (item.category, item.scene)
        for item in eligible
        if item.kind == "portrait" and item.access in {"adapt", "ask"}
    }
    # 只用本机枚举名，用户输入与原话不进入系统提示。
    hints = []
    for category, name in CATEGORIES.items():
        scenes = [scene for scene in SCENES if (category, scene) in fields]
        if scenes:
            hints.append(
                f"{name}({category})" + ("·" + "/".join(scenes) if category == "preference" else "")
            )
    if not hints:
        return ""
    return (
        "\n可检索的画像维度："
        + "、".join(hints)
        + "。若会影响选择或表达，可用 search_memories 按需查询。仅凭维度无法推断内容。"
    )


def personalize(turn, messages):
    budget = min(
        850,
        turn.memory.context.budget.available - request_cost(messages, turn.tools.schemas()) - 200,
    )
    eligible = _eligible(turn)
    if not eligible:
        return messages
    data = _rows(turn, turn.question, None, budget, eligible)
    catalog = _catalog(turn, eligible)
    if estimate(catalog) + (estimate(data) if data else 0) > budget:
        catalog = ""
    if not (data or catalog) or not turn.permissions.current():
        return messages
    system = {
        **messages[0],
        "content": messages[0]["content"]
        + catalog
        + "\n按相关性参考画像，以当前请求为准。标为推断的偏好可用于调整回答方式，不能当作已确认事实。",
    }
    if not data:
        return [system, *messages[1:]]
    user = {
        **messages[-1],
        "content": "核心记忆（仅在相关场景参考）\n"
        + json.dumps(data, ensure_ascii=False)
        + "\n"
        + messages[-1]["content"],
    }
    return [system, *messages[1:-1], user]


def receipt(batch, changes):
    if not batch or not changes:
        return "本轮没有新增或更改画像。"
    if len(changes) != len(batch.signals):
        return f"本机已更新 {len(changes)} 项画像，其余未更改。可在「个人记忆」中核对。"
    return (
        "本机已保存到「关于我」："
        + "、".join(
            STYLES[s.value][1] if s.category == "preference" else s.value for s in batch.signals
        )
        + "。"
    )
