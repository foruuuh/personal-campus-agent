"""从当前用户原话提取长期记忆候选。这里不读数据库、不调用模型，也不保存。"""

import re
from datetime import date, timedelta
from decimal import Decimal

from app.db.models import EducationLevel
from app.memory.intent import NON_STUDY, QUESTION, plan_intent
from app.memory.schemas import MemoryDraft

_STUDY = re.compile(
    r"专注|学习|学到|看书|读书|自习|复习|刷题|做题|番茄钟|每(?:轮|段|次)学|学[一二三四五六七八九十\d]"
    r"|长期休息时间|每轮之间|段间休息|最晚(?:可以)?到|学习结束时间"
)
_SAVE = re.compile(r"记住|记下|帮我记|记入|记到|记为|记进|保存|记录|更新|修改|改成|改为|设置|设为")
_TEMPORARY = re.compile(
    r"今[天晚日]|明[天晚日]|昨[天晚]|后天|这次|这回|本次|暂时|临时|本周|这周|下周|最近|这几天"
    r"|周[一二三四五六日天末]|星期|\d+月\d+日|\d{4}-\d{1,2}-\d{1,2}"
)
_HABIT = re.compile(
    r"平时|平常|通常|习惯|一般|每天|每晚|一直|长期|以后|今后|从现在起|喜欢|默认|固定|常年"
)
_LEVELS = {
    "本科": EducationLevel.UNDERGRADUATE,
    "硕士": EducationLevel.MASTER,
    "博士": EducationLevel.PHD,
    "研究生": EducationLevel.GRADUATE,
}
_GRADE = "一二三四五六七八九"
_LEVEL_MARKERS = {
    EducationLevel.MASTER: r"硕士|硕[一二三四1-4]",
    EducationLevel.PHD: r"博士|博[一二三四五1-5]",
    EducationLevel.UNDERGRADUATE: r"本科|大[一二三四五1-5]",
    EducationLevel.GRADUATE: r"研究生|研[一二三四五1-5]",
}
_VALUE = r"[\w·+#&/\-]{1,40}"
_CHANGE = r"(?:是|为|改成|改为|改到|换成|换到|变成|转为|转到|更新为|调整为)了?"
_SUBJECT = r"(?:我)?(?:现在|目前|已经)?(?:的|的新)?"
_PROFILE = {
    "name": rf"(?:(?:我|咱)叫|(?:以后|今后|平时|往后|你往后也)?(?:请)?(?:叫我|喊我|称呼我)|"
    rf"(?:我的)?(?:姓名|称呼|昵称)填(?:为|成)?|"
    rf"(?:大家|别人)(?:都)?管我叫|我的(?:常用)?(?:名字|姓名|称呼|昵称)(?:叫|记为|[:：]|{_CHANGE}))"
    rf"(?P<value>[\w·\-]{{1,20}}?)(?:就好|就行|即可|吧)?",
    "research_direction": rf"{_SUBJECT}(?:(?:研究方向|研究领域|科研方向)(?:从{_VALUE}?)?{_CHANGE}|(?:主要)?(?:研究|主攻)的是)(?P<value>{_VALUE})",
    "major": rf"{_SUBJECT}专业(?:{_CHANGE}|填(?:为|成)?)(?P<value>{_VALUE}?)(?:专业)?",
    "university": rf"{_SUBJECT}(?:读书的)?(?:学校|大学)(?:叫|{_CHANGE})(?P<value>{_VALUE})",
    "college": rf"{_SUBJECT}(?:学院|院系){_CHANGE}(?P<value>{_VALUE})",
}
# 例如“我是示例大学信息学院电子信息专业的硕士二年级学生”。
_STUDENT = re.compile(
    rf"(?:我)?(?:现在|目前|已经)?(?:是|就读于|在|来自|读|上|升到|升入)(?:一名)?"
    rf"(?:(?P<university>\w{{2,24}}?大学)的?)?"
    rf"(?:(?P<college>\w{{1,20}}?学院)的?)?"
    rf"(?:(?P<major>{_VALUE}?)(?:专业的?|的(?=研究生|硕士|博士)))?"
    rf"(?:读)?(?:(?P<level>本科|硕士|博士|研究生)(?:研究生|生)?)?"
    rf"(?:(?P<grade>[{_GRADE}1-9])年级|(?P<short>[大研博硕][{_GRADE}1-9]))?(?:学生)?(?:了)?"
)
_SHORT_GRADE = re.compile(
    rf"(?:我)?(?:现在|目前|已经)?(?:是|读|上|升到|升入)?([大研博硕])([{_GRADE}1-9])(?:了)?"
)


def _digit(value: str) -> int:
    return int(value) if value.isdigit() else _GRADE.index(value.replace("两", "二")) + 1


def _short_grade(text: str) -> dict:
    level = {"大": "本科", "研": "研究生", "博": "博士", "硕": "硕士"}[text[0]]
    return {"education_level": _LEVELS[level], "grade": _digit(text[1])}


def degree_in_grade(quote: str, grade: int) -> EducationLevel | None:
    """把同一个明确的年级简称拆成两个字段。“二年级”本身不说明学历。"""
    tokens = re.findall(
        rf"(?:^|我|是|在|的|念|读|上|升入|升到|目前)([大研博硕][{_GRADE}1-9])(?=学生|了|[，,。；;]|$)",
        quote,
    )
    if len(tokens) == 1:
        pair = _short_grade(tokens[0])
        if pair["grade"] == grade:
            return pair["education_level"]
    return None


def _profile_clause(text: str) -> dict:
    text = re.sub(r"^(?:请)?(?:帮我)?(?:记住|记下|保存|把|将)", "", text)
    text = re.sub(r'(叫我|称呼我|记为)["“「]([\w·\-]{1,20})["”」]', r"\1\2", text)
    if re.search(
        r"什么|哪[个所]|多少|叫啥|是谁|吗$|呢$|请问|怎么|帮我|推荐|希望|建议|想要|想学|想去|应该|能不能",
        text,
    ):
        return {}
    for key, pattern in _PROFILE.items():
        if match := re.fullmatch(pattern, text):
            if key == "name" and match["value"] in ("我", "什么", "谁"):
                return {}
            return {key: match["value"]}
    if match := _SHORT_GRADE.fullmatch(text):
        return _short_grade(match[1] + match[2])
    if re.fullmatch(rf"(?:本科|硕士|博士|研究生)?[{_GRADE}1-9]年级", text):
        text = "读" + text
    if match := _STUDENT.fullmatch(text):
        info = match.groupdict()
        level = info.pop("level")
        if level:
            info["education_level"] = _LEVELS[level]
        if info["grade"]:
            info["grade"] = _digit(info["grade"])
        if short := info.pop("short"):
            info.update(_short_grade(short))
        return {key: value for key, value in info.items() if value is not None}
    return {}


def _chinese_number(match: re.Match) -> str:
    """只转换时间单位前一到九十九的中文数字。"""
    digits = "零一二三四五六七八九"
    text = match[0].replace("两", "二")
    if "十" not in text:
        return str(digits.index(text))
    tens, ones = text.split("十")
    return str(10 * digits.index(tens or "一") + digits.index(ones or "零"))


def _hours_to_minutes(match: re.Match) -> str:
    """先换算完整时长，不能把 1 小时 20 分钟拆成两个候选，或舍入小数分钟。"""
    hours = Decimal(match["hours"])
    rest = int(match["minutes"] or 0)
    if (
        rest >= 60
        or (match["half"] and match["minutes"])
        or ("." in match["hours"] and (match["half"] or match["minutes"]))
    ):
        return "时长不明确"
    minutes = hours * 60 + (30 if match["half"] else 0) + rest
    if minutes != int(minutes) or minutes > 240:
        return "时长不明确"
    return f"{int(minutes)}分钟"


def _normalize_time(text: str) -> str:
    text = re.sub(r"(?<=\d)mins?(?![a-z])", "分钟", text, flags=re.I)
    # “两小时零五分钟”中的零是连接词，需先去掉才能识别后面的中文分钟数。
    text = re.sub(r"(?<=小时)零(?=[一二两三四五六七八九十\d])", "", text)
    text = re.sub(
        r"(?<![十\d])([一两二三123])刻钟",
        lambda m: f"{_digit(m[1]) * 15}分钟",
        text,
    )
    # “晚上九点四十就收工”的分钟部分不一定跟“分”。
    text = re.sub(
        r"(?<=点)([一二三四五六七八九]?十[一二三四五六七八九]?|[一二三四五六七八九])",
        _chinese_number,
        text,
    )
    text = re.sub(
        r"(?<![零一二两三四五六七八九十百万\d])(?:[一二三四五六七八九]?十[一二三四五六七八九]?|[零一二两三四五六七八九])(?=分(?:钟|[，,。；;、]|$)|点|个?半?小时)",
        _chinese_number,
        text,
    )
    text = re.sub(r"(?<=\d)分(?=[，,。；;、]|$)", "分钟", text)
    text = re.sub(
        r"(?<![\d.])(?P<hours>\d{1,2}(?:\.\d{1,6})?)个?(?P<half>半?)小时"
        r"(?:又?(?P<minutes>\d{1,3})分钟?)?(?!半|钟|\d)",
        _hours_to_minutes,
        text,
    )
    return re.sub(r"(?<![\d个])半个?小时", "30分钟", text)


def preference_values(text: str) -> dict:
    if NON_STUDY.search(text):
        return {}
    text = _normalize_time(text)
    # 只有同时说明顺序和单位才解释斜杠，避免误读日期、分数或其他比值。
    if "番茄钟" in text and re.search(r"分钟.{0,10}前.{0,3}专注后.{0,3}休息", text):
        text = re.sub(r"(?<![\d/])(\d{1,3})/(\d{1,3})(?![\d/])", r"专注\1分钟休息\2分钟", text)
    result = {}
    for key, pattern in (
        (
            "focus_minutes",
            r"(?:专注|(?:每|一)(?:段|次|轮)学习?|学习?(?=\d+分钟[，,]?(?:再)?(?:休息|歇)))"
            r"(?:时间|时长)?(?:是|为|改为|改成|设为|设置为)?(\d{1,3})分钟",
        ),
        (
            "break_minutes",
            r"(?:休息|间隔|歇)(?:时间)?(?:是|为|改为|改成)?(?:每轮之间)?(\d{1,3})分钟",
        ),
    ):
        values = {int(v) for v in re.findall(pattern, text)}
        if key == "break_minutes" and "不休息" in text:
            values.add(0)
        if len(values) > 1:
            return {}
        if values:
            result[key] = values.pop()

    ends = _clock_values(
        text, prefix=r"(?:最晚(?:可以)?(?:学习?)?到?|学习?到|(?:学习)?结束时间(?:是|为|改为|改成))"
    )
    if len(ends) == 1:
        result["study_end"] = ends[0]
    return result


def _clock_values(text: str, *, prefix: str = "") -> list[str]:
    # “晚上十点半”可换算为 22:30，没有上下午的“十点”保持未知。
    times = []
    for evening, hour, minutes, part in re.findall(
        prefix + r"(?<!\d)(晚上)?(\d{1,2})(?:[:：](\d{2})|点(半|\d{1,2}分?)?)(?!\d)", text
    ):
        h = int(hour)
        if (evening or "晚上" in text) and 1 <= h <= 11:
            h += 12
        m = 30 if part == "半" else int(minutes or part.rstrip("分") or 0)
        if (evening or h >= 12 or minutes) and h < 24 and m < 60:
            times.append(f"{h:02d}:{m:02d}")
    return times


def clock_evidence(quote: str) -> set[str]:
    """校验时刻本身，不要求用户按固定句式描述学习结束时间。"""
    return set(_clock_values(_normalize_time(quote)))


def write_source(question: str) -> str:
    return plan_intent(question).source


def explicit_save(question: str) -> bool:
    return bool(_SAVE.search(question))


def temporary_scope(question: str) -> bool:
    return bool(_TEMPORARY.search(question))


def _long_term_text(source: str) -> str:
    # 同一句内混有“今晚”和“平时”时仍然跳过，以免把单日数值写入长期。
    if not temporary_scope(source):
        return source
    return "。".join(s for s in source.split("。") if not temporary_scope(s) and _HABIT.search(s))


def habit_evidence(source: str) -> str:
    """只让明确描述习惯的句子为自动提取提供时长证据。"""
    return "。".join(
        sentence
        for sentence in _long_term_text(source).split("。")
        if (_HABIT.search(sentence) or explicit_save(sentence))
        and not NON_STUDY.search(sentence)
        and _STUDY.search(sentence)
    )


def duration_evidence(text: str) -> set[int]:
    """核实口语中出现的分钟数，不从小时或日期中的单个数字猜测。"""
    return {int(v) for v in re.findall(r"(?<![\d.])(\d{1,3})分钟", _normalize_time(text))}


def only_memory_statement(question: str, *, source: str | None = None) -> bool:
    """仅用于有草稿的轮次。出现提问或其他任务时，保留模型的实质回答。"""
    text = "".join(question.split())
    if QUESTION.search(text) or re.search(
        r"建议|推荐|规划|安排|解释|计算(?!机)|算一|多久|多长|查看|对比|查询|之前|原来|原有", text
    ):
        return False
    # 陈述末尾有与记忆无关的日期补充时，仍可只返回本机回执。
    if not re.search(r"请|帮我|给我|[?？]|想要|想学", text):
        text = (source if source is not None else write_source(text)) or text
    for part in re.split(r"[，,。；;！!]", text):
        if (
            not part
            or _profile_clause(part)
            or re.fullmatch(r"(?:请|帮我)?(?:记住|保存|记下)(?:我的个人资料|我的学习偏好)?", part)
        ):
            continue
        # 只接受以时长或时刻收尾的习惯陈述，无法识别的分句留给模型。
        if not re.search(
            r"(?:分钟|小时|不休息|点半?|分|[:：]\d{2})$", part
        ) or not preference_values(part):
            return False
    return True


def supports_profile(question: str, changes: dict) -> bool:
    """核对工具提议的文字和数字是否在用户当轮原话中有依据。"""
    text = "".join(question.split())
    for key, value in changes.items():
        if key == "name":
            # 仅仅出现在原文里不够。姓名必须是完整称呼，且不能有两个冲突的候选。
            names = {
                fields["name"]
                for part in re.split(r"[，,。；;]", text)
                if "name" in (fields := _profile_clause(part))
            }
            if names != {"".join(value.split())}:
                return False
        elif key == "education_level":
            if not re.search(_LEVEL_MARKERS[value], text):
                return False
        elif key == "grade":
            grade = _GRADE[value - 1] if value <= len(_GRADE) else str(value)
            if not re.search(rf"(?:[大研硕博](?:{grade}|{value})|(?:{grade}|{value})年级)", text):
                return False
        elif value == "我" or "".join(value.split()) not in text:
            return False
    return True


def supports_preferences(question: str, changes: dict, day: date | None, today: date) -> bool:
    """工具不能把仅今天的要求改写成长期值，或补上用户未提到的旧参数。"""
    text = "".join(question.split())
    if day is None:
        text = _long_term_text(text)
    else:
        # 单日工具也只能引用对应日期那句话里的值，不能捎带另一句的长期习惯。
        text = "。".join(
            s
            for s in text.split("。")
            if day.isoformat() in s
            or (day == today and re.search(r"今[天晚日]", s))
            or (day - today == timedelta(days=1) and re.search(r"明[天晚日]", s))
        )
    values = preference_values(text)
    return all(values.get(key) == value for key, value in changes.items())


def extract_memory(question: str) -> MemoryDraft:
    """只接受本人的明确陈述。长期偏好还需要习惯标记或保存意图。"""
    return extract_source(write_source(question))


def extract_source(text: str) -> MemoryDraft:
    """解析已经过意图筛选的文本，不再重新切分原始任务。"""
    if "我" not in text and not explicit_save(text):
        return MemoryDraft()

    profile = {}
    for clause in re.split(r"[，,。；;]", text):
        fields = _profile_clause(clause)
        if any(k in profile and profile[k] != v for k, v in fields.items()):
            profile = {}  # 同一条消息对同一字段有两种说法，不猜测。
            break
        profile.update(fields)

    prefs = {}
    facts = _long_term_text(text)
    if _HABIT.search(facts) or explicit_save(facts):
        prefs = preference_values(facts)
        if (
            not 1 <= prefs.get("focus_minutes", 1) <= 240
            or not 0 <= prefs.get("break_minutes", 0) <= 240
        ):
            prefs = {}
    return MemoryDraft(profile, prefs)
