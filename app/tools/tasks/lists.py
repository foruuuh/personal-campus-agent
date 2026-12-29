"""清单过滤、展示和离线命令。"""

from datetime import date, timedelta

from app.db.tasks import (
    Task,
    TaskBoard,
    describe,
)
from app.runtime.view_snapshot import TaskRef, ViewSnapshot
from app.runtime.working_memory import (
    TaskFilters,
    TaskFocus,
    WorkingMemory,
)


def _find_tasks(board: TaskBoard, today: date, filters: TaskFilters) -> list[Task]:
    tasks = [
        t
        for t in board.tasks(include_closed=filters.include_closed)
        if (not filters.topic or t.topic == filters.topic)
        and filters.title.casefold() in t.data.title.casefold()
    ]
    if filters.period in ("今天", "本周"):
        end = today if filters.period == "今天" else today + timedelta(days=6 - today.weekday())
        tasks = [t for t in tasks if t.data.due and t.data.due[:10] <= end.isoformat()]
    elif filters.period == "逾期":
        tasks = [t for t in tasks if t.overdue(today)]
    return tasks


def _task_focus(filters: TaskFilters, tasks: list[Task]) -> TaskFocus:
    return TaskFocus(filters=filters, snapshot=ViewSnapshot(tuple(map(_ref, tasks))))


def _ref(task: Task) -> TaskRef:
    return task.id, task.version


def _due_label(task: Task, today: date) -> str:
    """按本次查询的本地日期标注截止时间，保留原有的日期或分钟精度。"""
    due = task.data.due
    if not due:
        return "未设置"
    day = date.fromisoformat(due[:10])
    relative = {-1: "昨天", 0: "今天", 1: "明天"}.get((day - today).days)
    weekday = "周" + "一二三四五六日"[day.weekday()]
    label = f"{relative or weekday} {due}"
    return label + " · 已逾期" if task.overdue(today) else label


def _short_title_match(short: str, title: str) -> bool:
    # 允许省略标题中间一段（如「还书」和「还图书馆的书」）。仍须唯一匹配和预览。
    return any(
        title.startswith(short[:i]) and title.endswith(short[i:]) for i in range(1, len(short))
    )


def task_list(
    board: TaskBoard, today: date, period: str = "全部", *, working: WorkingMemory | None = None
) -> str:
    filters = (
        TaskFilters(include_closed=True) if period == "含已完成" else TaskFilters(period=period)
    )
    tasks = _find_tasks(board, today, filters)
    if working is not None:
        working.record(_task_focus(filters, tasks))
    heading = {
        "逾期": "已逾期任务",
        "今天": "今天到期及逾期",
        "本周": "本周内到期及逾期",
        "全部": "未完成任务",
        "含已完成": "全部任务",
    }[period]
    lines = [f"{heading} · {len(tasks)} 项 · 截至 {today}"]
    for t in tasks:
        detail = describe(t.data, t.topic, due_label=_due_label(t, today))
        lines.append(f"#{t.id} · 版本 {t.version}\n{detail}")
    if not tasks:
        lines.append("当前范围内没有符合条件的已确认任务。")
    return "\n\n".join(lines)


def quick_list(question: str) -> str | None:
    # 仅为常用清单提供无网络的快捷入口。开放式规划和变更仍交给模型判断。
    text = "".join(question.split()).rstrip("？?。")
    if text in (
        "我的任务",
        "我有哪些任务",
        "我的待办",
        "我有哪些待办",
        "查看任务",
        "我还有什么任务",
    ):
        return "全部"
    for prefix in ("本周", "这周", "今天"):
        if text.removeprefix("我") in {
            prefix + suffix
            for suffix in (
                "有什么任务",
                "有哪些任务",
                "有什么待办",
                "有哪些待办",
                "待办",
            )
        }:
            return "今天" if prefix == "今天" else "本周"
    return None
