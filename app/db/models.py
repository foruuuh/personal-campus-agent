"""每个 ORM 类对应一张表，每个实例对应一条记录。"""

from datetime import date, time

from sqlalchemy import CheckConstraint, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("length(trim(name)) > 0"),
        CheckConstraint("grade >= 1"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str]
    major: Mapped[str | None]
    grade: Mapped[int | None]

    preferences: Mapped[list["StudyPreference"]] = relationship(
        back_populates="user", cascade="all, delete-orphan", passive_deletes=True
    )


class StudyPreference(Base):
    __tablename__ = "study_preferences"
    __table_args__ = (
        UniqueConstraint("user_id", "only_on"),
        # SQLite 的 UNIQUE 允许多个 NULL，长期设置需要单独保证每人至多一条。
        Index(
            "uq_default_preferences", "user_id", unique=True, sqlite_where=text("only_on IS NULL")
        ),
        CheckConstraint("focus_minutes BETWEEN 1 AND 240"),
        CheckConstraint("break_minutes BETWEEN 0 AND 240"),
        CheckConstraint(
            "study_end IS NOT NULL OR focus_minutes IS NOT NULL OR break_minutes IS NOT NULL"
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    only_on: Mapped[date | None]  # NULL 表示长期，具体日期表示仅当天生效
    study_end: Mapped[time | None]
    focus_minutes: Mapped[int | None]
    break_minutes: Mapped[int | None]

    user: Mapped[User] = relationship(back_populates="preferences")
