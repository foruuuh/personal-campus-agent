"""桌面聊天历史。每次操作单独打开事务，模型生成期间不占用连接。"""

from dataclasses import dataclass, field
from datetime import datetime
from uuid import uuid4

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from app.db.claims import context_epoch
from app.db.models import (
    ChatBinding,
    ChatSession,
    ChatTurn,
    MemoryRevision,
    MemorySource,
    MemoryRecordRow,
    PortraitEntry,
    PortraitEvidence,
    TaskRevision,
    TaskRow,
    Topic,
    utc_now,
)

PAGE_SIZE = 20


@dataclass(frozen=True)
class ChatScope:
    main: bool = False
    topic_id: int | None = None

    def __post_init__(self):
        if self.main and self.topic_id is not None:
            raise ValueError("主聊天不属于单一专题")

    @property
    def independent(self):
        return not self.main and self.topic_id is None


MAIN = ChatScope(main=True)
INDEPENDENT = ChatScope()


@dataclass(frozen=True)
class TopicInfo:
    id: int
    name: str


def topic_for_owner(db: Session, owner: int, topic_id: int) -> Topic:
    topic = db.get(Topic, topic_id)
    if topic is None or topic.owner_id != owner:
        raise ValueError("专题不可用")
    return topic


@dataclass(frozen=True)
class ChatSummary:
    id: str
    title: str
    scope: ChatScope = INDEPENDENT
    turn_id: int | None = field(default=None, compare=False)
    final_answer: str | None = field(default=None, compare=False, repr=False)
    learned: tuple[str, ...] = field(default=(), compare=False)


@dataclass(frozen=True)
class Turn:
    id: int
    question: str
    answer: str
    context_epoch: int = 0
    allow_context: bool = True
    created_at: datetime | None = field(default=None, compare=False)


def chat_scope(db, owner: int, chat_id: str) -> ChatScope:
    """在已校验会话所有者的事务中核对专题归属。"""
    binding = db.get(ChatBinding, chat_id)
    if binding is None:
        return INDEPENDENT
    if binding.owner_id != owner:
        raise LookupError("会话不可用")
    return ChatScope(main=binding.topic_id is None, topic_id=binding.topic_id)


class History:
    def __init__(self, sessions: sessionmaker[Session], *, owner_id: int = 1):
        self.sessions = sessions
        self.owner_id = owner_id

    def topics(self) -> list[TopicInfo]:
        with self.sessions() as db:
            rows = db.execute(
                select(Topic.id, Topic.name)
                .where(Topic.owner_id == self.owner_id)
                .order_by(Topic.id)
            )
            return [TopicInfo(*r) for r in rows]

    def create_topic(self, name: str) -> TopicInfo:
        name = name.strip()
        if (
            not name.isprintable()
            or not 1 <= len(name) <= 40
            or name in ("主聊天", "临时对话", "独立对话")
        ):
            raise ValueError("请使用 1 到 40 个可见字符，避开系统会话名称。")
        with self.sessions.begin() as db:
            if db.scalar(
                select(Topic.id).where(Topic.owner_id == self.owner_id, Topic.name == name)
            ):
                raise ValueError("已有同名专题，请直接打开。")
            row = Topic(name=name, owner_id=self.owner_id)
            db.add(row)
            db.flush()
            return TopicInfo(row.id, row.name)

    def assign_topic(self, chat_id: str, topic_id: int) -> None:
        """对旧的独立会话只增加归属，不迁移原话或复制聊天。"""
        with self.sessions.begin() as db:
            topic_for_owner(db, self.owner_id, topic_id)
            chat = db.get(ChatSession, chat_id)
            if chat is None or chat.owner_id != self.owner_id or db.get(ChatBinding, chat_id):
                raise ValueError("只能归入当前账户的独立对话")
            chat.last_query = None
            db.add(ChatBinding(session_id=chat_id, owner_id=self.owner_id, topic_id=topic_id))

    def list_chats(self) -> list[ChatSummary]:
        stmt = (
            select(ChatSession.id, ChatSession.title, ChatBinding.topic_id, ChatBinding.session_id)
            .outerjoin(
                ChatBinding,
                (ChatBinding.session_id == ChatSession.id)
                & (ChatBinding.owner_id == self.owner_id),
            )
            .where(ChatSession.owner_id == self.owner_id)
            .order_by(ChatSession.updated_at.desc(), ChatSession.id)
        )
        with self.sessions() as db:
            return [
                ChatSummary(
                    key, title, ChatScope(main=bound is not None and topic is None, topic_id=topic)
                )
                for key, title, topic, bound in db.execute(stmt)
            ]

    def append(
        self,
        chat_id: str | None,
        question: str,
        answer: str,
        *,
        interaction_id: str | None = None,
        operation_ids: tuple[str, ...] = (),
        epoch: int | None = None,
        scope: ChatScope | None = None,
        allow_context: bool | None = None,
        last_query: str | None = None,
        memory_refs: list[str] | None = None,
        record_ids: tuple[str, ...] = (),
        learning=None,
        portrait_only: bool = False,
    ) -> ChatSummary:
        if not question.strip() or not answer.strip() or question.lstrip().startswith("/"):
            raise ValueError("只能保存完整的普通问答")
        with self.sessions.begin() as db:
            if chat_id is None:
                scope = scope or INDEPENDENT
                if scope.topic_id is not None:
                    topic_for_owner(db, self.owner_id, scope.topic_id)
                title = question.strip().splitlines()[0]
                chat = ChatSession(
                    id=uuid4().hex,
                    owner_id=self.owner_id,
                    title=title[:32] + ("…" if len(title) > 32 else ""),
                )
                db.add(chat)
                db.flush()
                if not scope.independent:
                    db.add(
                        ChatBinding(
                            session_id=chat.id, owner_id=self.owner_id, topic_id=scope.topic_id
                        )
                    )
            else:
                chat = db.scalar(
                    select(ChatSession).where(
                        ChatSession.id == chat_id, ChatSession.owner_id == self.owner_id
                    )
                )
                if chat is None:
                    raise LookupError("会话已不存在")
                actual = chat_scope(db, self.owner_id, chat.id)
                if scope is not None and scope != actual:
                    raise LookupError("会话归属已变化")
                scope = actual
                chat.updated_at = utc_now()
            if epoch is None:
                epoch = context_epoch(db, self.owner_id)
            # 和最终回复一起提交。普通问答覆盖旧引用，不从历史文本反推它。
            chat.last_query = last_query
            turn = ChatTurn(
                session_id=chat.id,
                question=question,
                answer=answer,
                context_epoch=epoch,
                allow_context=allow_context is not False,
                memory_refs=memory_refs,
            )
            db.add(turn)
            if interaction_id:
                source = db.get(MemorySource, interaction_id)
                if source is not None:
                    if (
                        source.owner_id != self.owner_id
                        or source.origin != "chat"
                        or source.archived_at is not None
                    ):
                        raise ValueError("来源不属于本次问答")
                    db.flush()
                    source.turn_id = turn.id
                    source.archived_at = turn.created_at
                # 主助手已确认写入的画像，在问答落库后绑定真实来源。
                for item in db.scalars(
                    select(PortraitEvidence)
                    .join(PortraitEntry)
                    .where(
                        PortraitEntry.owner_id == self.owner_id,
                        PortraitEntry.scope.in_([0, scope.topic_id or 0]),
                        PortraitEvidence.interaction_id == interaction_id,
                        PortraitEvidence.turn_id.is_(None),
                        PortraitEvidence.origin == "cli",
                    )
                ):
                    item.turn_id = turn.id
                    item.origin = "chat"
                    for version in db.scalars(
                        select(MemoryRecordRow)
                        .join(PortraitEntry, PortraitEntry.id == MemoryRecordRow.portrait_id)
                        .where(
                            MemoryRecordRow.owner_id == self.owner_id,
                            MemoryRecordRow.portrait_id == item.entry_id,
                            MemoryRecordRow.version == PortraitEntry.version,
                            MemoryRecordRow.source_id.is_(None),
                        )
                    ):
                        version.source_id = turn.id
                # 同轮可有多个已确认批次。按本机操作顺序给整轮分配唯一序号，
                # 批内相对顺序保留，来源与重放仍按独立 operation_id 核对。
                keys = (interaction_id, *operation_ids)
                revisions = db.scalars(
                    select(TaskRevision).where(TaskRevision.interaction_id.in_(keys))
                )
                ordered = sorted(
                    revisions, key=lambda rev: (keys.index(rev.interaction_id), rev.batch_index)
                )
                for index, revision in enumerate(ordered):
                    task = db.get(TaskRow, revision.task_id)
                    if (
                        task.owner_id != self.owner_id
                        or revision.origin != "chat"
                        or revision.archived_at
                        or scope.independent
                        or (not scope.main and scope.topic_id != task.topic_id)
                    ):
                        raise ValueError("任务变更与当前会话不符")
                    db.flush()
                    revision.batch_index = index
                    revision.turn_id = turn.id
                    revision.archived_at = turn.created_at
                    # 归档必须尊重会话层的决定，否则重启后写入任务的那轮又会消失。
                    if allow_context is None:
                        turn.allow_context = False
            db.flush()
            for record_id in record_ids:
                record = db.get(MemoryRecordRow, record_id)
                if (
                    record
                    and record.owner_id == self.owner_id
                    and record.source_id is None
                    and record.scope in (0, scope.topic_id)
                ):
                    record.source_id = turn.id
            learned = ()
            if learning:
                from app.memory.consolidation import archive

                if learning.topic != scope.topic_id or learning.interaction_id != interaction_id:
                    raise ValueError("画像来源与本次问答不符")
                learned = tuple(archive(db, self.sessions, self.owner_id, turn, learning))
                if portrait_only:
                    from app.memory.portrait import receipt

                    turn.answer = receipt(learning, learned)
            return ChatSummary(chat.id, chat.title, scope, turn.id, turn.answer, learned)

    def read(self, chat_id: str, *, before: int | None = None) -> tuple[list[Turn], bool]:
        """从新到旧分页，返回页内正序问答和是否还有更早记录。"""
        stmt = (
            select(
                ChatTurn.id,
                ChatTurn.question,
                ChatTurn.answer,
                ChatTurn.context_epoch,
                ChatTurn.allow_context,
                ChatTurn.created_at,
            )
            .join(ChatSession)
            .where(ChatSession.owner_id == self.owner_id, ChatSession.id == chat_id)
            .order_by(ChatTurn.id.desc())
            .limit(PAGE_SIZE + 1)
        )
        if before is not None:
            stmt = stmt.where(ChatTurn.id < before)
        with self.sessions() as db:
            rows = db.execute(stmt).all()
        return [Turn(*row) for row in reversed(rows[:PAGE_SIZE])], len(rows) > PAGE_SIZE

    def linked_claim_count(self, chat_id: str) -> int:
        """同一字段有多个历史版本时，删除提示中只计一次。"""
        stmt = (
            select(func.count(MemoryRevision.claim_id.distinct()))
            .join(MemorySource, MemorySource.id == MemoryRevision.source_id)
            .join(ChatTurn, ChatTurn.id == MemorySource.turn_id)
            .join(ChatSession, ChatSession.id == ChatTurn.session_id)
            .where(
                ChatSession.id == chat_id,
                ChatSession.owner_id == self.owner_id,
                MemorySource.owner_id == self.owner_id,
            )
        )
        with self.sessions() as db:
            return db.scalar(stmt) or 0

    def linked_task_count(self, chat_id: str) -> int:
        with self.sessions() as db:
            return (
                db.scalar(
                    select(func.count(TaskRevision.task_id.distinct()))
                    .join(TaskRow, TaskRow.id == TaskRevision.task_id)
                    .join(ChatTurn, ChatTurn.id == TaskRevision.turn_id)
                    .join(ChatSession, ChatSession.id == ChatTurn.session_id)
                    .where(
                        ChatSession.id == chat_id,
                        ChatSession.owner_id == self.owner_id,
                        TaskRow.owner_id == self.owner_id,
                    )
                )
                or 0
            )

    def delete(self, chat_id: str) -> None:
        from app.db.portrait import remove_sources

        with self.sessions.begin() as db:
            remove_sources(db, self.owner_id, chat_id)
            db.execute(
                delete(MemoryRecordRow).where(
                    MemoryRecordRow.owner_id == self.owner_id,
                    MemoryRecordRow.status == "pending",
                    MemoryRecordRow.source_id.in_(
                        select(ChatTurn.id).where(ChatTurn.session_id == chat_id)
                    ),
                )
            )
            db.execute(
                delete(ChatSession).where(
                    ChatSession.id == chat_id, ChatSession.owner_id == self.owner_id
                )
            )
