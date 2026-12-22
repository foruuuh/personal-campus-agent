"""调用方负责开启事务。这里的函数让多次修改可以一起提交或回滚。"""

from dataclasses import dataclass
from datetime import date, time

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.db.claims import PREFERENCE_FIELDS, WriteSource, record_changes, snapshot
from app.db.models import EducationLevel, StudyPreference, User


def save_profile(
    session: Session, user_id: int, name: str, major: str | None = None, grade: int | None = None
) -> User:
    """兼容 /profile 命令，只替换称呼、专业、年级，保留其他字段。"""
    if not name.strip() or (
        grade is not None and (type(grade) is not int or not 1 <= grade <= 2**63 - 1)
    ):
        raise ValueError("请填写称呼，年级应为正整数")
    user = session.get(User, user_id)
    before = snapshot(user, ("name", "major", "grade"))
    if user is None:
        user = User(id=user_id)
        session.add(user)
    user.name = name.strip()
    user.major = (major or "").strip() or None
    user.grade = grade
    session.flush()
    record_changes(session, user_id, None, before, snapshot(user, before))
    return user


def update_profile(
    session: Session,
    user_id: int,
    *,
    name: str | None = None,
    university: str | None = None,
    college: str | None = None,
    major: str | None = None,
    education_level: EducationLevel | None = None,
    grade: int | None = None,
    research_direction: str | None = None,
    source: WriteSource | None = None,
) -> User:
    """只修改明确提供的字段。聊天工具不能用 null 清空资料。"""
    values = {
        "name": name,
        "university": university,
        "college": college,
        "major": major,
        "education_level": education_level,
        "grade": grade,
        "research_direction": research_direction,
    }
    changes = {key: value for key, value in values.items() if value is not None}
    if not changes or any(isinstance(v, str) and not v.strip() for v in changes.values()):
        raise ValueError("请至少提供一项有效资料")
    if grade is not None and (type(grade) is not int or not 1 <= grade <= 2**63 - 1):
        raise ValueError("年级应为正整数")
    user = session.get(User, user_id)
    before = snapshot(user, changes)
    if user is None:
        user = User(id=user_id, name="我")
        session.add(user)
    for key, value in changes.items():
        setattr(user, key, value)
    session.flush()
    record_changes(session, user_id, None, before, snapshot(user, before), source)
    return user


def _find(session: Session, user_id: int, only_on: date | None) -> StudyPreference | None:
    return session.scalar(
        select(StudyPreference).where(
            StudyPreference.user_id == user_id, StudyPreference.only_on == only_on
        )
    )


def set_preferences(
    session: Session,
    user_id: int,
    *,
    only_on: date | None = None,
    study_end: time | None = None,
    focus_minutes: int | None = None,
    break_minutes: int | None = None,
    source: WriteSource | None = None,
) -> None:
    """更新指定范围内用户明确填写的字段，保留其他值。"""
    if study_end is None and focus_minutes is None and break_minutes is None:
        raise ValueError("至少设置一项学习偏好")
    if focus_minutes is not None and (
        type(focus_minutes) is not int or not 1 <= focus_minutes <= 240
    ):
        raise ValueError("专注时长应为 1 到 240 分钟")
    if break_minutes is not None and (
        type(break_minutes) is not int or not 0 <= break_minutes <= 240
    ):
        raise ValueError("休息时长应为 0 到 240 分钟")
    if session.get(User, user_id) is None:
        raise ValueError("用户不存在")

    row = _find(session, user_id, only_on)
    before = snapshot(row, PREFERENCE_FIELDS)
    if row is None:
        row = StudyPreference(user_id=user_id, only_on=only_on)
        session.add(row)
    if study_end is not None:
        row.study_end = study_end
    if focus_minutes is not None:
        row.focus_minutes = focus_minutes
    if break_minutes is not None:
        row.break_minutes = break_minutes
    session.flush()
    record_changes(session, user_id, only_on, before, snapshot(row, before), source)


@dataclass(frozen=True)
class StudySettings:
    study_end: time | None = None
    focus_minutes: int | None = None
    break_minutes: int | None = None


def get_stored_preferences(session: Session, user_id: int, day: date | None) -> StudySettings:
    """写入前只对比目标记录，避免把长期值当成已经设置的单日例外。"""
    row = _find(session, user_id, day)
    if row is None:
        return StudySettings()
    return StudySettings(row.study_end, row.focus_minutes, row.break_minutes)


def get_preferences(session: Session, user_id: int, day: date | None = None) -> StudySettings:
    """不传日期只查长期值。传日期时逐字段应用例外，缺失的值保持未知。"""
    rows = session.scalars(
        select(StudyPreference).where(
            StudyPreference.user_id == user_id,
            or_(StudyPreference.only_on.is_(None), StudyPreference.only_on == day),
        )
    )
    by_day = {row.only_on: row for row in rows}
    defaults = by_day.get(None)
    override = by_day.get(day) if day else None

    def value(field):
        specific = getattr(override, field, None)
        # 休息 0 分钟是有效值，不能用 or 回退。
        return specific if specific is not None else getattr(defaults, field, None)

    return StudySettings(value("study_end"), value("focus_minutes"), value("break_minutes"))


def clear_preferences(session: Session, user_id: int, only_on: date | None = None) -> None:
    """仅删除一个日期或长期设置，其他日期不受影响。"""
    row = _find(session, user_id, only_on)
    if row is not None:
        before = snapshot(row, PREFERENCE_FIELDS)
        session.delete(row)
        record_changes(session, user_id, only_on, before, snapshot(None, before))
