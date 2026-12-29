"""体育场馆查询。对话只记录筛选条件，场地余量必须重新查询。"""

import re
from dataclasses import dataclass, field, replace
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
    elapsed: bool = False  # 已到开场时刻，保留校方原始 enabled 供核对。
    ended: bool = False

    @property
    def state(self) -> str:
        if self.ended:
            return "已结束"
        if self.elapsed:
            return "已开始"
        if self.enabled is False:
            return "不可选"
        if self.enabled is not True:
            return "未知"
        if self.courts is None:
            return "查余量"
        if any(c.available is True for c in self.courts):
            return "可预约"
        if self.courts and all(c.available is False for c in self.courts):
            return "不可用"
        return "未知"

    @property
    def quote(self) -> str:
        """只汇总这个时段已确认可预约的报价，不用旧订单、不可用场地或缺失值估价。"""
        if self.elapsed or self.enabled is not True or not self.courts:
            return ""
        prices = {c.price for c in self.courts if c.available is True}
        missing = None in prices
        prices.discard(None)
        if not prices:
            return "校方未报价" if missing else ""
        summary = next(iter(prices)) if len(prices) == 1 else "多种报价"
        return summary + ("，部分未报价" if missing else "")


@dataclass(frozen=True)
class Schedule:
    catalog: tuple[Activity, ...]
    dates: tuple[date, ...]
    query: SportsQuery
    slots: tuple[Slot, ...] = ()
    message: str = ""
    checked_at: datetime = field(default_factory=lambda: datetime.now(CHINA))
    availability: Literal["unchecked", "available", "unavailable", "unknown"] = "unchecked"

    @property
    def scoped_slots(self) -> tuple[Slot, ...]:
        """只判断筛选范围内完整落入的场次。桌面选时列表仍可展示全天。"""
        if not self.query.time_range:
            return self.slots
        start, end = clocks(self.query.time_range)
        selected = []
        for slot in self.slots:
            left, right = clocks(slot.time)
            if start <= left and right <= end:
                selected.append(slot)
        return tuple(selected)

    @property
    def report(self):
        """独立回执带上筛选条件。页面和聊天卡片已展示这些字段，只显示解释。"""
        if self.availability != "unavailable":
            return self.message
        q = self.query
        scope = " · ".join(filter(None, (str(q.day), q.campus, q.sport, q.mode, q.time_range)))
        return f"{scope} 暂无可预约。{self.message}"

    def unavailable(self, reason: str):
        return replace(self, availability="unavailable", message=reason)

    def assess(self):
        """空响应、未查询和不可用分别处理。找到一个可用场地就足以证明有余量。"""
        if not self.slots:
            return replace(self, availability="unknown", message="校方未返回当天时段，余量未知。")
        slots = self.scoped_slots
        if not slots:
            return self.unavailable("校方时段表中没有完整落在指定范围内的场次。")
        upcoming = [s for s in slots if not s.elapsed]
        if not upcoming:
            if all(s.ended for s in slots):
                latest = max(clocks(s.time)[1] for s in slots)
                return self.unavailable(
                    f"所选范围内的末场已于 {latest} 结束（深圳时间 {self.checked_at:%H:%M} 查询）。"
                )
            latest = max(clocks(s.time)[0] for s in slots)
            return self.unavailable(
                f"所选范围内的末场已于 {latest} 开始（深圳时间 {self.checked_at:%H:%M} 查询）。"
            )
        candidates = [s for s in upcoming if s.enabled is not False]
        if not candidates:
            return self.unavailable("校方将尚未开始的时段全部标为不可选，未说明原因。")
        if any(c.available is True for s in candidates for c in s.courts or ()):
            return replace(self, availability="available")
        if any(s.enabled is True and s.courts is None for s in candidates):
            return self  # 只查了时段表，仍可按需查询场地。
        if any(s.enabled is not True for s in candidates):
            return replace(
                self, availability="unknown", message="时段可选状态不完整，无法核实余量。"
            )
        if any(not s.courts for s in candidates):
            return replace(
                self, availability="unknown", message="校方返回的场地列表不完整，余量未知。"
            )
        if any(c.available is not False for s in candidates for c in s.courts):
            return replace(self, availability="unknown", message="部分场地状态未知，无法核实余量。")
        return self.unavailable(
            f"已核对 {len(candidates)} 个可选时段，校方返回的场地均不可用，未说明原因。"
        )
