"""体育场馆查询。对话只记录筛选条件，场地余量必须重新查询。"""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

CHINA = timezone(timedelta(hours=8))
MODES = {"包场": "1.0", "散场": "2.0"}


class SportsError(Exception):
    """可向用户显示的错误，不含学校接口返回的原文。"""


def clocks(value: str) -> tuple[str, str]:
    times = []
    for item in value.split("-"):
        match = re.fullmatch(r"(\d{1,2}):([0-5]\d)(?::00)?", item.strip())
        if not match:
            raise ValueError("时段格式应为 HH:MM-HH:MM")
        text = f"{int(match[1]):02}:{match[2]}"
        if text > "24:00":
            raise ValueError("时刻超出范围")
        times.append(text)
    if len(times) != 2 or times[0] >= times[1]:
        raise ValueError("时段起止时间无效")
    return times[0], times[1]


class SportsQuery(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    campus: str | None = Field(None, min_length=1, max_length=32, description="如粤海、丽湖")
    sport: str | None = Field(None, min_length=1, max_length=48, description="运动项目，如羽毛球")
    mode: Literal["包场", "散场"] | None = Field(None, description="未指定时优先包场")
    day: date | None = Field(None, description="深圳当地日期 YYYY-MM-DD，省略可查开放日期")
    time_range: str | None = Field(None, description="如 19:00-21:00，查区间内完整时段的场地")

    @field_validator("campus")
    @classmethod
    def clean_campus(cls, value):
        if value == "校区":
            raise ValueError("请提供校区名称")
        return value.removesuffix("校区") if value else None

    @field_validator("time_range")
    @classmethod
    def clean_range(cls, value):
        return "-".join(clocks(value)) if value else None


class VenueSearch(SportsQuery):
    """只读查询策略，不加入预约参数或跨轮筛选条件。"""

    first_available: bool = Field(
        False,
        description="只需知道哪些馆有空场时用 true。逐时段查到各馆有空场即停，未指定范围时从尚未开始的可选时段查起。",
    )


@dataclass(frozen=True)
class Activity:
    campus: str
    sport: str
    mode: str
    # 校方编码仅供客户端构造下一步请求。
    campus_code: str = field(repr=False)
    sport_code: str = field(repr=False)
    venues: tuple[tuple[str, str], ...] = ()

    @property
    def names(self):
        return tuple(dict.fromkeys(name for _, name in self.venues))

    def matches(self, query: SportsQuery) -> bool:
        return (
            (not query.campus or self.campus == query.campus)
            and (not query.sport or self.sport == query.sport)
            and (not query.mode or self.mode == query.mode)
        )


@dataclass(frozen=True)
class Court:
    venue: str
    name: str
    available: bool | None
    price: str | None = None
    wid: str = field(default="", repr=False)
    venue_code: str = field(default="", repr=False)
    area_code: str = field(default="", repr=False)


@dataclass(frozen=True)
class Slot:
    time: str
    enabled: bool | None
    courts: tuple[Court, ...] | None = None  # None 未查询，空元组是校方返回空列表。


@dataclass(frozen=True)
class Schedule:
    catalog: tuple[Activity, ...]
    dates: tuple[date, ...]
    query: SportsQuery
    slots: tuple[Slot, ...] = ()
    message: str = ""
    checked_at: datetime = field(default_factory=lambda: datetime.now(CHINA))
