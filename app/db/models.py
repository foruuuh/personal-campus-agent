"""每个 ORM 类对应一张表，每个实例对应一条记录。"""

from datetime import UTC, date, datetime, time
from enum import StrEnum

from sqlalchemy import (
    JSON,
    CheckConstraint,
    Enum,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class EducationLevel(StrEnum):
    UNDERGRADUATE = "undergraduate"
    GRADUATE = "graduate"
    MASTER = "master"
    PHD = "phd"


EDUCATION_LABELS = {
    EducationLevel.UNDERGRADUATE: "本科",
    EducationLevel.GRADUATE: "研究生（未区分硕博）",
    EducationLevel.MASTER: "硕士研究生",
    EducationLevel.PHD: "博士研究生",
}


def utc_now() -> datetime:
    # SQLite 的 DATETIME 不携带时区，所有时间统一按 UTC 读写。
    return datetime.now(UTC).replace(tzinfo=None)


class ChatSession(Base):
    __tablename__ = "chat_sessions"
    __table_args__ = (Index("ix_chat_owner_updated", "owner_id", "updated_at"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    # 本机账户可以没有个人资料。清除资料也不应级联删除对话。
    owner_id: Mapped[int]
    title: Mapped[str]
    last_query: Mapped[str | None]
    updated_at: Mapped[datetime] = mapped_column(default=utc_now)


class ChatTurn(Base):
    """一条记录就是一次完整问答。临时片段和工具消息不进入这张表。"""

    __tablename__ = "chat_turns"
    __table_args__ = (Index("ix_chat_turns_session_id", "session_id", "id"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    session_id: Mapped[str] = mapped_column(ForeignKey("chat_sessions.id", ondelete="CASCADE"))
    question: Mapped[str]
    answer: Mapped[str]
    context_epoch: Mapped[int] = mapped_column(server_default="0")
    allow_context: Mapped[bool] = mapped_column(server_default="1")
    memory_refs: Mapped[list[str] | None] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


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

    university: Mapped[str | None]
    college: Mapped[str | None]
    research_direction: Mapped[str | None]
    education_level: Mapped[EducationLevel | None] = mapped_column(
        Enum(
            EducationLevel,
            values_callable=lambda levels: [item.value for item in levels],
            native_enum=False,
            validate_strings=True,
            create_constraint=True,
            length=16,
        )
    )
    created_at: Mapped[datetime | None] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime | None] = mapped_column(default=utc_now, onupdate=utc_now)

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


class MemoryClaimRow(Base):
    """一条可独立管理的记忆。当前值仍由 users 或 study_preferences 保存。"""

    __tablename__ = "memory_claims"
    __table_args__ = (
        UniqueConstraint("owner_id", "field", "scope"),
        CheckConstraint("policy IN ('ask', 'local')"),
        CheckConstraint("version >= 1"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    field: Mapped[str]
    scope: Mapped[str]  # global 或 ISO 日期。空日期不能用于 SQLite 唯一约束。
    version: Mapped[int]
    policy: Mapped[str] = mapped_column(default="ask")
    core_version: Mapped[int | None]


class MemorySource(Base):
    """一次已提交的操作可支持多条记忆。对话原文只保存在 chat_turns。"""

    __tablename__ = "memory_sources"
    __table_args__ = (
        CheckConstraint("origin IN ('manual', 'chat', 'correction', 'legacy')"),
        Index("ix_memory_sources_owner", "owner_id"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    origin: Mapped[str]
    recorded_at: Mapped[datetime] = mapped_column(default=utc_now)
    # 删除原会话会清空 turn_id。仍要区分原文被删除与从未归档，避免重绑。
    archived_at: Mapped[datetime | None]
    turn_id: Mapped[int | None] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="SET NULL"), unique=True
    )


class MemoryRevision(Base):
    __tablename__ = "memory_revisions"
    __table_args__ = (UniqueConstraint("claim_id", "source_id"),)

    claim_id: Mapped[str] = mapped_column(
        ForeignKey("memory_claims.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(primary_key=True)
    source_id: Mapped[str] = mapped_column(ForeignKey("memory_sources.id", ondelete="CASCADE"))


class ContextEpoch(Base):
    """独立于个人资料，删除账户资料后也不能重新启用旧上下文。"""

    __tablename__ = "context_epochs"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    epoch: Mapped[int]


class Topic(Base):
    __tablename__ = "topics"
    __table_args__ = (UniqueConstraint("owner_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    name: Mapped[str]


class ChatBinding(Base):
    """没有绑定的存量会话保持独立。每个账户只能绑定一个主聊天。"""

    __tablename__ = "chat_bindings"
    __table_args__ = (
        Index("uq_main_chat", "owner_id", unique=True, sqlite_where=text("topic_id IS NULL")),
    )

    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[int]
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id"))


class TaskRow(Base):
    """任务身份和当前版本。完成或取消后释放同名待办的唯一约束。"""

    __tablename__ = "tasks"
    __table_args__ = (
        UniqueConstraint("owner_id", "topic_id", "open_title"),
        Index(
            "uq_main_open_task",
            "owner_id",
            "open_title",
            unique=True,
            sqlite_where=text("topic_id IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    topic_id: Mapped[int | None] = mapped_column(ForeignKey("topics.id"))
    version: Mapped[int]
    open_title: Mapped[str | None]


class TaskRevision(Base):
    """每次确认保存一份结构化状态。原话只通过归档问答定位。"""

    __tablename__ = "task_revisions"
    __table_args__ = (
        UniqueConstraint("interaction_id", "batch_index", name="uq_task_batch_interaction_id"),
        UniqueConstraint("turn_id", "batch_index", name="uq_task_batch_turn_id"),
        CheckConstraint("priority IN ('low','medium','high')", name="ck_task_priority"),
        CheckConstraint("batch_index >= 0", name="ck_task_index"),
        CheckConstraint("status IN ('todo','doing','done','cancelled')"),
        CheckConstraint("origin IN ('manual','chat')"),
    )

    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str]
    due: Mapped[str | None]  # YYYY-MM-DD 或 YYYY-MM-DD HH:MM，保留用户提供的精度。
    status: Mapped[str]
    progress: Mapped[str]
    dependency: Mapped[str]
    origin: Mapped[str]
    interaction_id: Mapped[str]
    batch_index: Mapped[int] = mapped_column(server_default="0")
    priority: Mapped[str] = mapped_column(server_default="medium")
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    turn_id: Mapped[int | None] = mapped_column(ForeignKey("chat_turns.id", ondelete="SET NULL"))
    archived_at: Mapped[datetime | None]


class ReminderSettings(Base):
    __tablename__ = "reminder_settings"
    __table_args__ = (
        CheckConstraint("lead_minutes BETWEEN 0 AND 1440"),
        CheckConstraint("daily_hour BETWEEN 0 AND 23"),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    lead_minutes: Mapped[int]
    daily_hour: Mapped[int]
    desktop_alerts: Mapped[bool]


class TaskReminderState(Base):
    """只保留当前截止点的投递状态。任务的日期和文本始终从版本记录读取。"""

    __tablename__ = "task_reminder_states"
    __table_args__ = (
        CheckConstraint("stage IN ('soon', 'today', 'overdue', 'kept', 'snoozed')"),
        CheckConstraint("(stage = 'snoozed') = (resume_at IS NOT NULL)"),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    task_id: Mapped[int] = mapped_column(
        ForeignKey("tasks.id", ondelete="CASCADE"), primary_key=True
    )
    version: Mapped[int]
    stage: Mapped[str]
    resume_at: Mapped[datetime | None]


class DailyBriefing(Base):
    """每个工作区一行。投递和模型请求按各自的本地日期去重。"""

    __tablename__ = "daily_briefings"
    __table_args__ = (
        CheckConstraint("hour BETWEEN 0 AND 23"),
        CheckConstraint("minute BETWEEN 0 AND 59"),
        CheckConstraint("(signature IS NULL) = (plan_json IS NULL)"),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    hour: Mapped[int]
    minute: Mapped[int]
    use_model: Mapped[bool]
    desktop_alerts: Mapped[bool]
    delivered_day: Mapped[date | None]
    model_day: Mapped[date | None]
    model_pending: Mapped[bool] = mapped_column(server_default="0")
    signature: Mapped[str | None]
    plan_json: Mapped[str | None]


class ChatDigest(Base):
    """同一个会话只保留一个摘要，原始问答仍由 chat_turns 管理。"""

    __tablename__ = "chat_digests"

    session_id: Mapped[str] = mapped_column(
        ForeignKey("chat_sessions.id", ondelete="CASCADE"), primary_key=True
    )
    epoch: Mapped[int]
    through_id: Mapped[int]
    covered: Mapped[int]
    notes: Mapped[str]


class PortraitEntry(Base):
    __tablename__ = "portrait_entries"
    __table_args__ = (UniqueConstraint("owner_id", "scope", "scene", "slot"),)

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    scope: Mapped[int]  # 0 全局，否则为已核对归属的专题编号
    scene: Mapped[str]
    category: Mapped[str]
    slot: Mapped[str]
    value: Mapped[str]
    basis: Mapped[str]
    local_only: Mapped[bool]
    core_version: Mapped[int | None]
    version: Mapped[int]
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)


class PortraitEvidence(Base):
    """只记来源指针。用户主动查看时才在本机读取原话。"""

    __tablename__ = "portrait_evidence"

    entry_id: Mapped[str] = mapped_column(
        ForeignKey("portrait_entries.id", ondelete="CASCADE"), primary_key=True
    )
    interaction_id: Mapped[str] = mapped_column(primary_key=True)
    turn_id: Mapped[int | None] = mapped_column(ForeignKey("chat_turns.id", ondelete="CASCADE"))
    origin: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)


class PortraitOptOut(Base):
    __tablename__ = "portrait_opt_out"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(primary_key=True)


class MemoryOptions(Base):
    __tablename__ = "memory_options"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    background: Mapped[bool]
    interval: Mapped[int]
    batch_size: Mapped[int]
    auto_notes: Mapped[bool]


class MemoryJob(Base):
    """仅指向已归档的用户轮次，无原文副本。"""

    __tablename__ = "memory_jobs"

    turn_id: Mapped[int] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True
    )
    owner_id: Mapped[int]
    interaction_id: Mapped[str]
    topic_id: Mapped[int | None]
    scene: Mapped[str]
    signals: Mapped[str]


class SZUNoticeRow(Base):
    """本机账号与公文编号共同确定一条记录，清除个人资料不影响收件箱。"""

    __tablename__ = "szu_notices"
    __table_args__ = (
        Index("ix_szu_notices_owner_date", "owner_id", "listed_on"),
        Index("ix_szu_notices_owner_read", "owner_id", "read_at"),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    notice_id: Mapped[str] = mapped_column(primary_key=True)
    id_key: Mapped[str]
    title: Mapped[str]
    category: Mapped[str]
    listed_on: Mapped[date | None]
    event_time: Mapped[str | None]
    location: Mapped[str | None]
    first_seen_at: Mapped[datetime] = mapped_column(default=utc_now)
    read_at: Mapped[datetime | None]
    # 只存输入指纹与兴趣序号。画像或标题变更后不再使用旧判断。
    filter_key: Mapped[str | None]
    interest_index: Mapped[int | None]
    # 只在打开详情时读取，列表查询无需加载正文。
    detail_json: Mapped[str | None] = mapped_column(deferred=True)


class SZUSectionState(Base):
    """每个栏目最近一次成功补抓时，首页该栏目显示的内容指纹。"""

    __tablename__ = "szu_section_state"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    category: Mapped[str] = mapped_column(primary_key=True)
    home_signature: Mapped[str]


class SZUInboxSettings(Base):
    """同步配置与最近一次完整检查，不保存浏览器凭据或画像文本。"""

    __tablename__ = "szu_inbox_settings"
    owner_id: Mapped[int] = mapped_column(primary_key=True)
    interval: Mapped[int] = mapped_column(server_default="0")
    personalized: Mapped[bool] = mapped_column(server_default="1")
    desktop_alerts: Mapped[bool] = mapped_column(server_default="0")
    llm_filter: Mapped[bool] = mapped_column(server_default="0")
    last_sync: Mapped[datetime | None]


class CampusIdentity(Base):
    """本机用户与认证系统的关联。凭据、Cookie 和验证码均不入库。"""

    __tablename__ = "campus_identities"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    realm: Mapped[str] = mapped_column(primary_key=True)
    login_ref: Mapped[str]


class CampusSessionRef(Base):
    """站点与 SSO 会话的凭据库槽位。可以只保存会话，不保存密码。"""

    __tablename__ = "campus_session_refs"

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    realm: Mapped[str] = mapped_column(primary_key=True)
    session_ref: Mapped[str]
    account_key: Mapped[str | None]  # 旧版槽位在下次显式认证后补齐。
    sites: Mapped[list[str]] = mapped_column(JSON)
    active: Mapped[bool]


class WorkspaceDevice(Base):
    """旧库升级时为游客分配新空间，原记录保留在原 owner 下等待认领。"""

    __tablename__ = "workspace_devices"

    device: Mapped[int] = mapped_column(primary_key=True)
    salt: Mapped[str]
    active_owner: Mapped[int | None]
    guest_owner: Mapped[int]
    legacy_pending: Mapped[bool]
    legacy_candidate: Mapped[int | None]


class CampusWorkspace(Base):
    """仅绑定已验证的校园身份，不保存明文学号。"""

    __tablename__ = "campus_workspaces"
    __table_args__ = (
        UniqueConstraint("device", "account_key"),
        Index("uq_workspace_portal", "device", "portal_key", unique=True),
        Index("uq_workspace_device_owner", "device", "owner_id", unique=True),
    )

    owner_id: Mapped[int] = mapped_column(primary_key=True)
    device: Mapped[int] = mapped_column(ForeignKey("workspace_devices.device"))
    account_key: Mapped[str]
    mask: Mapped[str]
    portal_key: Mapped[str | None]  # 仅在办事大厅验证身份后绑定。


class CampusWorkspaceAlias(Base):
    """经核验的其他登录名。联合外键保证别名与工作区属于同一设备。"""

    __tablename__ = "campus_workspace_aliases"
    __table_args__ = (
        ForeignKeyConstraint(
            ["device", "owner_id"],
            ["campus_workspaces.device", "campus_workspaces.owner_id"],
            onupdate="CASCADE",
            ondelete="CASCADE",
        ),
    )

    device: Mapped[int] = mapped_column(primary_key=True)
    account_key: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int]


class SportsPlan(Base):
    """只有用户在预约卡片勾选的联动保存在本机。校方订单号和认证信息不落盘。"""

    __tablename__ = "sports_plans"
    owner_id: Mapped[int] = mapped_column(primary_key=True)
    order_key: Mapped[str] = mapped_column(primary_key=True)
    account_key: Mapped[str]
    starts: Mapped[int]
    pending: Mapped[bool]
    add_task: Mapped[bool]
    task_id: Mapped[int | None] = mapped_column(ForeignKey("tasks.id", ondelete="SET NULL"))
    remind_at: Mapped[int | None]


class SportsOperation(Base):
    """提交前的本地操作日志。只存核对所需的摘要、用户的联动选择及状态。"""

    __tablename__ = "sports_operations"
    __table_args__ = (
        Index(
            "uq_sports_active_operation",
            "owner_id",
            "account_key",
            "action",
            "target_key",
            unique=True,
            sqlite_where=text(
                "status IN ('unverified', 'pending_payment', 'booked', 'cancelled_order')"
            ),
        ),
        Index("ix_sports_operation_status", "owner_id", "status", "account_key"),
    )
    owner_id: Mapped[int] = mapped_column(primary_key=True)
    operation_id: Mapped[str] = mapped_column(primary_key=True)
    run_id: Mapped[str | None]
    account_key: Mapped[str]
    action: Mapped[str]
    target_key: Mapped[str]
    location_key: Mapped[str | None]
    order_key: Mapped[str | None]
    previous_keys: Mapped[list[str]] = mapped_column(JSON)
    starts: Mapped[int]
    add_task: Mapped[bool]
    minutes: Mapped[int | None]
    status: Mapped[str]
    created_at: Mapped[datetime] = mapped_column(default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(default=utc_now, onupdate=utc_now)


class MemoryRecordRow(Base):
    """一个 series 表示同一件事。改变内容时另写一版，旧版不再参与当前召回。"""

    __tablename__ = "memory_records"
    __table_args__ = (
        UniqueConstraint("series", "version"),
        Index("ix_record_scope", "owner_id", "scope", "status"),
        Index("uq_current_record", "series", unique=True, sqlite_where=text("status = 'active'")),
        CheckConstraint("kind in ('fact','episode')"),
        CheckConstraint("status in ('active','past','pending')"),
    )

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int]
    series: Mapped[str]
    version: Mapped[int]
    scope: Mapped[int]
    kind: Mapped[str]
    title: Mapped[str]
    content: Mapped[str]
    status: Mapped[str]
    day: Mapped[date | None]
    updated: Mapped[datetime] = mapped_column(default=utc_now)
    local_only: Mapped[bool]
    reviewed: Mapped[bool]
    portrait_id: Mapped[str | None] = mapped_column(
        ForeignKey("portrait_entries.id", ondelete="CASCADE")
    )
    source_id: Mapped[int | None] = mapped_column(ForeignKey("chat_turns.id", ondelete="SET NULL"))


class MemoryProposal(Base):
    """有归档来源的待审核资料和画像。删除来源时同步删除未处理建议。"""

    __tablename__ = "memory_proposals"

    id: Mapped[str] = mapped_column(primary_key=True)
    owner_id: Mapped[int] = mapped_column(index=True)
    turn_id: Mapped[int] = mapped_column(ForeignKey("chat_turns.id", ondelete="CASCADE"))
    payload: Mapped[dict] = mapped_column(JSON)
