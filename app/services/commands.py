"""用户主动输入的本地命令。个人资料和查询结果不加入模型上下文。"""

from datetime import date, datetime
from shlex import split

from app.campus.szu.query import local_notices
from app.db.models import EDUCATION_LABELS
from app.db.portrait import BASIS, CATEGORIES, SCENES, display
from app.knowledge.tools import local_search
from app.memory import MemoryManager
from app.memory.dates import parse_day
from app.tools.tasks import task_list

HELP = """本地命令
/knowledge 关键词               查深大办事指南，如校园卡、成绩复查、奖学金
/notices [讲座] [本周] [未读] [推荐] [关键词]    在本机查询公文通
/tasks [今天|本周|含已完成]      查看当前范围的已确认任务，默认列出未完成任务
/portrait                       查看动态画像与依据数量
/profile                       查看资料
/profile 称呼 专业 年级          只设置这三项，专业或年级可用 - 留空
/profile delete                删除个人资料、偏好、画像和经历记录，需确认
/prefs                         查看长期偏好
/prefs 21:00 45 10             设置结束时间、专注分钟数、休息分钟数
/prefs 今天 22:00               仅覆盖当天结束时间
/prefs 明天                     查看指定日期的有效偏好
/prefs 今天 reset               清除当天例外，省略日期则清除长期偏好
日期可以用今天、明天或 YYYY-MM-DD。"""


def _profile(memory: MemoryManager, args: list[str], confirm) -> str:
    if args and memory.temporary:
        return "临时对话不会修改个人资料。请在普通对话中设置。"
    if not args:
        user = memory.get_profile()
        if user is None:
            return "还没有个人资料。输入 /help 查看设置方法。"
    elif args == ["delete"]:
        if not memory.has_personal_data():
            return "没有可删除的资料。"
        if not confirm(
            "将删除本机个人资料、学习偏好、动态画像、经历与事实的所有版本及待审建议，保留聊天记录"
        ):
            return "已取消"
        memory.delete_profile()
        return "已删除个人资料和学习偏好。动态画像、经历与事实和待审建议已清空。"
    elif len(args) == 3:
        name, major, grade = args
        if grade != "-" and not grade.isdecimal():
            raise ValueError("年级请填正整数或 -")
        user = memory.set_basic_profile(
            name,
            None if major == "-" else major,
            None if grade == "-" else int(grade),
        )
    else:
        raise ValueError("用法为 /profile 称呼 专业 年级")
    return (
        f"称呼 {user.name} · 学校 {user.university or '未设置'} · 学院 {user.college or '未设置'}\n"
        f"专业 {user.major or '未设置'} · 学历阶段 {EDUCATION_LABELS.get(user.education_level, '未设置')}"
        f" · 年级 {user.grade or '未设置'} · 研究方向 {user.research_direction or '未设置'}"
    )


def _prefs(memory: MemoryManager, args: list[str], today: date, confirm) -> str:
    day = None
    if args and ":" not in args[0] and args[0] != "reset":
        day = parse_day(args.pop(0), today)

    scope = str(day) if day else "长期"
    if args and memory.temporary:
        return "临时对话不会修改学习偏好。请在普通对话中设置。"
    if args == ["reset"]:
        if not confirm(f"将清除{scope}设置"):
            return "已取消"
        prefs = memory.clear_preferences(day)
    elif args:
        if len(args) not in (1, 3):
            raise ValueError("用法为 /prefs [日期] 21:00 [45 10]")
        try:
            end = datetime.strptime(args[0], "%H:%M").time()
            focus, pause = (int(args[1]), int(args[2])) if len(args) == 3 else (None, None)
        except ValueError:
            raise ValueError("结束时间请用 HH:MM，专注和休息时长请填整数分钟") from None
        prefs = memory.set_preferences(
            only_on=day,
            study_end=end,
            focus_minutes=focus,
            break_minutes=pause,
        )
    else:
        prefs = memory.get_preferences(day)

    end_text = prefs.study_end.strftime("%H:%M") if prefs.study_end else "未设置"
    focus_text = f"{prefs.focus_minutes} 分钟" if prefs.focus_minutes is not None else "未设置"
    pause_text = f"{prefs.break_minutes} 分钟" if prefs.break_minutes is not None else "未设置"
    return f"{scope} · 最晚学到 {end_text} · 专注 {focus_text} · 休息 {pause_text}"


def local_command(memory: MemoryManager, line: str, *, today: date, confirm) -> str:
    command, *args = split(line)
    if command == "/knowledge":
        return local_search(" ".join(args))
    if command in ("/tasks", "/notices"):
        # 用户即将看到另一张仅本机可见的清单，不能再用旧清单解析序号。
        memory.focus = memory.related = None
        memory.pending_is_latest = False
        if memory.pending_choice:
            memory.pending_action = None
    if command == "/notices":
        return local_notices(memory.inbox, args, today)
    if command == "/portrait":
        store = memory.portrait
        if not store:
            return "当前会话不使用动态画像。"
        if args:
            raise ValueError("用法为 /portrait")
        rows = [
            f"{CATEGORIES[r.category]} · {SCENES[r.scene]} · {display(r)} · {BASIS[r.basis]} · {len(store.sources(r))} 条依据"
            for r in store.entries()
        ]
        return "关于我 · 可在桌面「个人记忆」管理\n" + ("\n".join(rows) or "暂无画像。")
    if command == "/tasks":
        if not memory.board:
            return "请在主聊天或专题中查看任务。"
        period = args[0] if args else "全部"
        if len(args) > 1 or period not in ("全部", "今天", "本周", "含已完成"):
            raise ValueError("用法为 /tasks [今天|本周|含已完成]")
        return task_list(memory.board, today, period)
    if command == "/profile":
        return _profile(memory, args, confirm)
    if command == "/prefs":
        return _prefs(memory, args, today, confirm)
    if command == "/help":
        return HELP
    return "未知命令。输入 /help 查看本地命令。"
