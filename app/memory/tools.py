"""一次提问使用一套工具。用户身份、日期和确认入口都由本机提供。"""

import json
from collections.abc import Callable
from datetime import date, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker

from app.db.models import User
from app.db.profiles import get_preferences, save_profile, set_preferences
from app.memory.dates import parse_day
from app.tool_calling import build_registry
from app.tool_registry import Tool, ToolRegistry

LABELS = {
    "name": "称呼",
    "major": "专业",
    "grade": "年级",
    "study_end": "最晚结束时间",
    "focus_minutes": "专注分钟数",
    "break_minutes": "休息分钟数",
}


class MemoryArgs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class ProfileQuery(MemoryArgs):
    fields: list[Literal["name", "major", "grade"]] = Field(min_length=1, max_length=3)


class PreferenceScope(MemoryArgs):
    scope: str = Field(
        description="必填，长期、今天、明天或 YYYY-MM-DD",
        pattern=r"^(长期|今天|明天|[0-9]{4}-[0-9]{2}-[0-9]{2})$",
    )

    def resolve(self, today: date) -> date | None:
        if self.scope == "长期":
            return None
        return parse_day(self.scope, today)


class PreferenceQuery(PreferenceScope):
    fields: list[Literal["study_end", "focus_minutes", "break_minutes"]] = Field(
        min_length=1, max_length=3
    )


class PreferenceUpdate(PreferenceScope):
    study_end: str | None = Field(default=None, pattern=r"^([01][0-9]|2[0-3]):[0-5][0-9]$")
    focus_minutes: int | None = Field(default=None, ge=1, le=240)
    break_minutes: int | None = Field(default=None, ge=0, le=240)


def _preview(values: dict) -> str:
    # 引号和转义让昵称中的换行等字符无法伪造确认提示。
    return "、".join(
        f"{LABELS[key]} {json.dumps(value, ensure_ascii=False) if value is not None else '未设置'}"
        for key, value in values.items()
    )


def build_chat_tools(
    sessions: sessionmaker[Session],
    *,
    user_id: int,
    today: date,
    confirm: Callable[[str], bool],
    notify: Callable[[str], None],
) -> ToolRegistry:
    tools = build_registry()
    declined = False
    proposed = False

    def approve(message: str) -> bool:
        nonlocal declined
        if not confirm(message):
            declined = True
            notify("已取消，本轮不再请求个人记忆授权。")
            return False
        return True

    def share(label: str, values: dict) -> dict:
        if not approve(f"将向模型发送{label} · {_preview(values)}"):
            return {"status": "cancelled"}
        # 后续计算可能复用刚读出的时长，避免在 trace 里再次打印它们。
        tools.hide_details()
        return {"status": "ok", **values}

    def profile(args: ProfileQuery) -> dict:
        if declined:
            return {"status": "cancelled"}
        with sessions() as session:
            user = session.get(User, user_id)
            values = {key: getattr(user, key, None) for key in args.fields}
        return share("个人资料", values)

    def preferences(args: PreferenceQuery) -> dict:
        if declined:
            return {"status": "cancelled"}
        try:
            day = args.resolve(today)
        except (ValueError, OverflowError):
            return {"error": "范围请用长期、今天、明天或 YYYY-MM-DD"}
        with sessions() as session:
            prefs = get_preferences(session, user_id, day)
            values = {key: getattr(prefs, key) for key in args.fields}
        if values.get("study_end") is not None:
            values["study_end"] = values["study_end"].strftime("%H:%M")
        return share(f"学习偏好（{day or '长期'}）", values)

    def update(args: PreferenceUpdate) -> dict:
        nonlocal proposed
        if declined:
            return {"status": "cancelled"}
        if proposed:
            return {"status": "skipped", "reason": "本轮已处理过保存请求，请勿重复提交"}
        changes = args.model_dump(exclude={"scope"}, exclude_none=True)
        if not changes:
            return {"error": "请至少提供一项明确的偏好"}
        try:
            day = args.resolve(today)
            end = time.fromisoformat(args.study_end) if args.study_end else None
        except (ValueError, OverflowError):
            return {"error": "请检查日期和结束时间，结束时间用 HH:MM"}

        proposed = True
        label = f"仅 {day}" if day else "长期"
        if not approve(f"将保存到本机（{label}） · {_preview(changes)}"):
            return {"status": "cancelled"}

        # 确认之后才开启写事务。等数据库提交成功再告知用户，后续模型失败也有回执。
        with sessions.begin() as session:
            if session.get(User, user_id) is None:
                save_profile(session, user_id, "我")
            set_preferences(
                session,
                user_id,
                only_on=day,
                study_end=end,
                focus_minutes=args.focus_minutes,
                break_minutes=args.break_minutes,
            )
        notify(f"本机已保存学习偏好（{label}）。")
        return {"status": "saved"}

    tools.register(
        Tool(
            "get_user_profile",
            "查询当前用户的称呼、专业或年级，只选需要的字段。",
            ProfileQuery,
            profile,
        )
    )
    tools.register(
        Tool(
            "get_study_preferences",
            f"查询长期偏好或指定日实际生效的偏好。今天是 {today}。只选需要的字段。",
            PreferenceQuery,
            preferences,
        )
    )
    tools.register(
        Tool(
            "propose_preference_update",
            "用户明确要求保存本人的学习偏好时调用，需本机确认。只填要改的字段，结束时间用 HH:MM。"
            "范围不清先追问。不能删除、保存他人习惯或代替用户确认。",
            PreferenceUpdate,
            update,
        )
    )
    return tools
