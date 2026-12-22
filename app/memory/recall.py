"""只根据本轮原始问题选择字段。这里不连接数据库，也不发送模型请求。"""

import json
import re
from dataclasses import dataclass
from datetime import date
from enum import StrEnum

from app.memory.dates import parse_day

# 字段使用白名单。提到“专业”不需要同时共享学校、称呼等其他资料。
PROFILE_TERMS = {
    "name": ("我叫什么", "我的名字", "姓名", "称呼", "昵称", "我是谁", "我叫啥"),
    "university": ("学校", "哪所大学", "哪个大学", "哪家大学", "就读院校", "母校"),
    "college": ("学院", "院系"),
    "major": ("专业",),
    "education_level": ("学历", "本科", "硕士", "博士", "研究生", "研几", "博几"),
    "grade": ("年级", "大几", "研几", "博几", "读几年"),
    "research_direction": ("研究方向", "研究领域", "科研方向", "我研究什么"),
}
DURATIONS = ("focus_minutes", "break_minutes")
BLOCK_MEMORY = re.compile(
    r"(?:不要|不用|别|禁止|不许|无需|不想|不使用).{0,8}(?:记忆|资料|档案|偏好|历史记录|个人信息)"
)


class MemoryStatus(StrEnum):
    """本轮最近一次记忆查询的结果。值沿用已有的工具协议。"""

    FOUND = "ok"
    NOT_SET = "not_set"
    DECLINED = "cancelled"
    ERROR = "error"


@dataclass(frozen=True)
class RecallPlan:
    profile: tuple[str, ...] = ()
    preferences: tuple[str, ...] = ()
    day: date | None = None  # None 表示长期偏好
    blocked: bool = False


def is_profile_lookup(question: str) -> bool:
    """只识别单纯核对身份的问法。包含代写、计算等其他任务时保留完整工具。"""
    text = "".join(question.split()).rstrip("。？！?!")
    text = re.sub(r"^(?:请问|请告诉我|你知道|你还记得|你记得|还记得)[，,]?", "", text)
    text = re.sub(r"[？?。，,]?(?:请)?用一句话回答$", "", text).rstrip("吗呢呀啊？?")
    parts = re.split(r"[、，,]|以及|和", text)
    return all(
        re.fullmatch(
            r"我?(?:现在|目前)?(?:是谁|叫什么(?:名字)?|叫啥(?:名字)?|在哪[所个]大学|在哪个(?:学校|学院)|"
            r"是?什么专业的?|是?(?:读?[研大博]几|几年级)|"
            r"的?(?:名字|姓名|学校|专业|学院|年级|学历|研究方向|研究领域|个人资料)"
            r"(?:是(?:什么|哪[所个]))?)",
            part,
        )
        for part in parts
    )


def _profile_fields(text: str) -> tuple[str, ...]:
    if not re.search(
        r"我(?:现在|目前)?(?:的|是|叫|在|读|学|就读|研究|大几|研几|博几|什么|哪|几)"
        r"|个人资料|本地资料|保存的|档案里|关于我",
        text,
    ):
        return ()
    fields = tuple(
        key for key, words in PROFILE_TERMS.items() if any(word in text for word in words)
    )
    if fields:
        return fields
    if re.search(
        r"我的(?:个人)?(?:信息|资料|档案)(?:吗|有|是|都|[？?。，,]|$)"
        r"|(?:查|看|记得).{0,6}(?:个人资料|本地资料)",
        text,
    ):
        return tuple(PROFILE_TERMS)
    if re.search(r"我的(?:学术|学习|专业)?背景", text):
        return ("major", "education_level", "grade", "research_direction")
    return ()


def direct_profile_fields(question: str, plan: RecallPlan) -> tuple[str, ...]:
    """只决定本地回复的措辞。即使问题明确禁止检索，也能识别询问的字段。"""
    if not plan.blocked:
        return plan.profile if is_profile_lookup(question) else ()
    text = BLOCK_MEMORY.sub("", "".join(question.split())).strip("，,。？！?!")
    text = text.removeprefix("猜猜")
    return _profile_fields(text) if is_profile_lookup(text) else ()


def _study_fields(text: str) -> tuple[str, ...]:
    habit = re.search(
        r"我的?(?:平时|通常|习惯|偏好|惯例|日常|长期|学习习惯|学习偏好)"
        r"|按(?:照)?.{0,4}(?:习惯|惯例|偏好)|(?:查|看).{0,5}学习偏好",
        text,
    )
    planning = re.search(r"学习计划|学习安排|安排.{0,6}学习|规划.{0,6}学习", text)
    end = re.search(r"最晚.{0,6}学|学(?:习)?到几点|学习结束时间|几点结束学习", text)
    focus = re.search(r"专注|每(?:次|段|轮)学", text)
    pause = re.search(r"休息|段间|间隔", text)
    rounds = re.search(r"[一二两三四五六七八九十几多少0-9]+[段轮]|总耗时|总时长|一共多久", text)
    if not habit:
        # 普通知识问答和别人建议的时间表不应触发个人检索。
        if "我" not in text or not (
            end
            or (planning and re.search(r"给我|帮我|适合我|为我|我的", text))
            or (rounds and re.search(r"我.{0,8}学", text))
            or (
                (focus or pause)
                and re.search(r"我.{0,4}(?:每|专注|休息).{0,6}(?:多久|几分钟|多长)", text)
            )
        ):
            return ()

    fields = []
    if planning or (
        habit
        and not (rounds or end or focus or pause)
        and re.search(r"学习习惯|学习偏好|长期设置", text)
    ):
        fields = [*DURATIONS, "study_end"]
    else:
        if rounds or focus:
            fields.append("focus_minutes")
        if rounds or pause:
            fields.append("break_minutes")
        if end:
            fields.append("study_end")

    # 当前问题已明确提供的参数优先，不必再取相应的历史值。
    supplied = {
        "focus_minutes": r"(?:专注|每[段轮次](?:学习?)?)\d+分",
        "break_minutes": r"(?:休息|间隔)\d+分|不休息",
        "study_end": r"(?:学到|最晚|截至)\d+(?:点|:|：)",
    }
    return tuple(key for key in fields if not re.search(supplied[key], text))


def plan_recall(question: str, today: date) -> RecallPlan:
    text = "".join(question.split())
    if BLOCK_MEMORY.search(text):
        return RecallPlan(blocked=True)
    # 对写入、自我介绍、当前对话、第三人和假设场景，不提前读取个人数据。
    if re.search(
        r"记住|请保存|帮我保存|更新|改成|改为|改一下|改下|修改|删除|清空|忘掉|不要记录|刚才|上面说|这段对话"
        r"|室友|同学|朋友|同事|他[的叫是]|她[的叫是]|假设|如果|举例|假如"
        r"|我叫(?!什么|啥)|我是(?!谁|哪|什么|几|大几|研几|博几|本科还是|硕士还是)"
        r"|我的(?:专业|研究方向|名字|学校|学院)是(?!什么|啥|哪|谁)",
        text,
    ):
        return RecallPlan()

    profile = _profile_fields(text)
    preferences = _study_fields(text)
    if not preferences:
        return RecallPlan(profile=profile)

    # 只自动解析单一时间范围。多天比较、模糊日期继续交给原有工具处理。
    scopes = set(re.findall(r"今天|今晚|明天|明晚|平时|通常|长期|\d{4}-\d{1,2}-\d{1,2}", text))
    if len(scopes) > 1 or re.search(r"昨天|后天|下周|周[一二三四五六日天]|\d+月\d+", text):
        return RecallPlan(profile=profile)
    scope = next(iter(scopes), "今天")
    if scope in ("平时", "通常", "长期"):
        day = None
    else:
        try:
            day = parse_day({"今晚": "今天", "明晚": "明天"}.get(scope, scope), today)
        except (ValueError, OverflowError):
            return RecallPlan(profile=profile)
    return RecallPlan(profile=profile, preferences=preferences, day=day)


def inject_context(messages: list[dict], data: dict) -> list[dict]:
    """把只读数据放在用户层。保留原始问题供短期记忆使用，不把用户输入升级为系统指令。"""
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    question = messages[-1]["content"]
    content = f"本轮本地记忆（当前用户本人的只读 JSON 资料）\n{payload}\n\n本轮用户问题\n{question}"
    return [*messages[:-1], {**messages[-1], "content": content}]
