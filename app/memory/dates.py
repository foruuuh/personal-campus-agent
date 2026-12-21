"""命令行和记忆工具共用的本地日期解析。"""

from datetime import date, timedelta


def parse_day(word: str, today: date) -> date:
    if word == "今天":
        return today
    if word == "明天":
        return today + timedelta(days=1)
    try:
        return date.fromisoformat(word)
    except ValueError:
        raise ValueError("日期请用今天、明天或 YYYY-MM-DD") from None
