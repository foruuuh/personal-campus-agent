"""用户主动输入的本地命令。个人资料和查询结果不加入模型上下文。"""

from datetime import date, datetime, timedelta
from shlex import split

from sqlalchemy.orm import Session

from app.db.models import User
from app.db.profiles import clear_preferences, get_preferences, save_profile, set_preferences
from app.tool_calling import StudyArgs, study_time

# 当前只有一个本地账户。以后接入登录时由会话提供 user_id。
LOCAL_USER = 1
HELP = """本地命令
/profile                       查看资料
/profile 称呼 专业 年级          设置资料，专业或年级可用 - 留空
/profile delete                删除个人资料和所有偏好，需确认
/prefs                         查看长期偏好
/prefs 21:00 45 10             设置结束时间、专注分钟数、休息分钟数
/prefs 今天 22:00               仅覆盖当天结束时间
/prefs 明天                     查看指定日期的有效偏好
/prefs 今天 reset               清除当天例外，省略日期则清除长期偏好
/study 3 明天                   按当天偏好计算 3 段总耗时，默认今天
日期可以用今天、明天或 YYYY-MM-DD。"""


def parse_day(word: str, today: date) -> date:
    if word == "今天":
        return today
    if word == "明天":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(word)
    except ValueError:
        raise ValueError("日期请用今天、明天或 YYYY-MM-DD") from None


def _profile(session: Session, args: list[str], confirm) -> str:
    user = session.get(User, LOCAL_USER)
    if not args:
        if user is None:
            return "还没有个人资料。输入 /help 查看设置方法。"
    elif args == ["delete"]:
        if user is None:
            return "没有可删除的资料。"
        if not confirm("将删除本机个人资料和全部学习偏好"):
            return "已取消"
        session.delete(user)
        return "已删除个人资料和学习偏好。"
    elif len(args) == 3:
        name, major, grade = args
        if grade != "-" and not grade.isdecimal():
            raise ValueError("年级请填正整数或 -")
        user = save_profile(
            session,
            LOCAL_USER,
            name,
            None if major == "-" else major,
            None if grade == "-" else int(grade),
        )
    else:
        raise ValueError("用法为 /profile 称呼 专业 年级")
    return f"称呼 {user.name} · 专业 {user.major or '未设置'} · 年级 {user.grade or '未设置'}"


def _prefs(session: Session, args: list[str], today: date, confirm) -> str:
    day = None
    if args and ":" not in args[0] and args[0] != "reset":
        day = parse_day(args.pop(0), today)

    scope = str(day) if day else "长期"
    if args == ["reset"]:
        if not confirm(f"将清除{scope}设置"):
            return "已取消"
        clear_preferences(session, LOCAL_USER, day)
    elif args:
        if len(args) not in (1, 3):
            raise ValueError("用法为 /prefs [日期] 21:00 [45 10]")
        try:
            end = datetime.strptime(args[0], "%H:%M").time()
            focus, pause = (int(args[1]), int(args[2])) if len(args) == 3 else (None, None)
        except ValueError:
            raise ValueError("结束时间请用 HH:MM，专注和休息时长请填整数分钟") from None
        if session.get(User, LOCAL_USER) is None:
            save_profile(session, LOCAL_USER, "我")
        set_preferences(
            session,
            LOCAL_USER,
            only_on=day,
            study_end=end,
            focus_minutes=focus,
            break_minutes=pause,
        )

    prefs = get_preferences(session, LOCAL_USER, day)
    end_text = prefs.study_end.strftime("%H:%M") if prefs.study_end else "未设置"
    focus_text = f"{prefs.focus_minutes} 分钟" if prefs.focus_minutes is not None else "未设置"
    pause_text = f"{prefs.break_minutes} 分钟" if prefs.break_minutes is not None else "未设置"
    return f"{scope} · 最晚学到 {end_text} · 专注 {focus_text} · 休息 {pause_text}"


def local_command(session: Session, line: str, *, today: date, confirm) -> str:
    command, *args = split(line)
    if command == "/profile":
        return _profile(session, args, confirm)
    if command == "/prefs":
        return _prefs(session, args, today, confirm)
    if command == "/study":
        if len(args) not in (1, 2) or not args[0].isdecimal() or int(args[0]) < 1:
            raise ValueError("用法为 /study 段数 [日期]，段数至少为 1")
        day = parse_day(args[1], today) if len(args) == 2 else today
        prefs = get_preferences(session, LOCAL_USER, day)
        if prefs.focus_minutes is None or prefs.break_minutes is None:
            return "还缺少专注或休息时长。可用 /prefs 21:00 45 10 设置。"
        result = study_time(
            StudyArgs(
                sessions=int(args[0]),
                focus_minutes=prefs.focus_minutes,
                break_minutes=prefs.break_minutes,
            )
        )
        return (
            f"{day} 学习 {result['study']} 分钟，段间休息共 {result['rest']} 分钟，"
            f"总计 {result['total']} 分钟。"
        )
    if command == "/help":
        return HELP
    return "未知命令。输入 /help 查看本地命令。"
