"""校验候选值的表示与单位。这里只换算已经指定的值，不决定字段、主体或保存意图。"""

import re
from decimal import Decimal

from app.db.models import EducationLevel

_GRADE = "一二三四五六七八九"
_LEVEL_MARKERS = {
    EducationLevel.MASTER: r"硕士|硕[一二三四五六七八九1-9]",
    EducationLevel.PHD: r"博士|博[一二三四五六七八九1-9]",
    EducationLevel.UNDERGRADUATE: r"本科|大[一二三四五六七八九1-9]",
    EducationLevel.GRADUATE: r"研究生|研[一二三四五六七八九1-9]",
}


def level_matches(value: EducationLevel, quote: str) -> bool:
    return value.value in quote or bool(re.search(_LEVEL_MARKERS[value], quote))


def grade_matches(value: int, quote: str) -> bool:
    if not 1 <= value <= len(_GRADE):
        return False
    number = f"[{value}{_GRADE[value - 1]}]"
    return bool(re.search(rf"[大研硕博]{number}(?![0-9])|(?<![0-9十]){number}年级", quote))


def _digit(value: str) -> int:
    return int(value) if value.isdigit() else _GRADE.index(value.replace("两", "二")) + 1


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


def duration_evidence(text: str) -> set[int]:
    """核实口语中出现的分钟数，不从小时或日期中的单个数字猜测。"""
    return {int(v) for v in re.findall(r"(?<![\d.])(\d{1,3})分钟", _normalize_time(text))}


def clock_evidence(quote: str) -> set[str]:
    """仅对单个时间表达式换算 12/24 小时制，不将另一处的时间修饰词带过来。"""
    times = set()
    for period, hour, minutes, part in re.findall(
        r"(?<!\d)(上午|早上|下午|晚上|晚)?(\d{1,2})(?:[:：](\d{2})|点(半|\d{1,2}分?)?)(?!\d)",
        _normalize_time(quote),
    ):
        h = int(hour)
        if period in ("下午", "晚上", "晚") and 1 <= h <= 11:
            h += 12
        m = 30 if part == "半" else int(minutes or part.rstrip("分") or 0)
        if (period or h >= 12 or minutes) and h < 24 and m < 60:
            times.add(f"{h:02d}:{m:02d}")
    return times
