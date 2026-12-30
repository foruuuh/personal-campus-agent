"""每段对话独立维护有限的短期上下文。会话服务负责历史归档。"""

import json
from contextlib import AbstractContextManager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import date, time

from sqlalchemy import delete, select
from sqlalchemy.orm import Session, sessionmaker

from app.campus.szu.inbox import NoticeInbox
from app.db import claims, profiles
from app.db.claims import MemoryClaim, SharePolicy, WriteSource
from app.db.history import INDEPENDENT, ChatScope, chat_scope
from app.db.models import (
    ChatDigest,
    ChatSession,
    ChatTurn,
    EducationLevel,
    MemoryJob,
    MemoryProposal,
    MemoryRecordRow,
    MemoryRevision,
    MemorySource,
    PortraitEntry,
    User,
)
from app.db.portrait import Portrait
from app.db.tasks import TaskBoard
from app.memory.background import BackgroundMemory, LearningJob
from app.memory.schemas import PROFILE_FIELDS, ProfileMemory, StudyPreferences
from app.memory.short_term import Digest, ShortTermMemory
from app.memory.store import MemoryItem, MemoryStore
from app.runtime.working_memory import (
    Focus,
    PausedTasks,
    PendingAction,
    PendingSelection,
    SavedQuery,
    TopicMemory,
)


@dataclass(frozen=True)
class UserProfile:
    """只带业务字段的只读快照。数据库会话结束后仍可安全读取。"""

    name: str
    university: str | None
    college: str | None
    major: str | None
    education_level: EducationLevel | None
    grade: int | None
    research_direction: str | None


def _snapshot(user: User) -> UserProfile:
    return UserProfile(
        name=user.name,
        university=user.university,
        college=user.college,
        major=user.major,
        education_level=user.education_level,
        grade=user.grade,
        research_direction=user.research_direction,
    )


class MemoryManager:
    def __init__(
        self,
        sessions: sessionmaker[Session] | None = None,
        *,
        user_id: int = 1,
        max_turns: int | None = None,
        budget=None,
        temporary: bool = False,
        scope: ChatScope = INDEPENDENT,
        personal_mode: bool = False,
        background: BackgroundMemory | None = None,
    ):
        self.context = ShortTermMemory(max_turns=max_turns, budget=budget)
        self._sessions = sessions
        self._user_id = user_id
        self.temporary = temporary
        # 桌面和终端使用个人模式。临时会话仍不连接个人工具。
        self.personal_mode = personal_mode and not temporary
        self.portrait = Portrait(sessions, user_id) if sessions and not temporary else None
        self.long_term = MemoryStore(sessions, user_id) if self.portrait else None
        self.inbox = NoticeInbox(sessions, owner_id=user_id) if sessions and not temporary else None
        if background and (background.owner != user_id or background.sessions is not sessions):
            raise ValueError("后台学习必须使用当前账户和数据库。")
        self.background = (
            (background or BackgroundMemory(sessions, user_id)) if self.portrait else None
        )
        self.pending_learning: LearningJob | None = None
        self.memory_refs: set[str] = set()
        self.new_record_ids: list[str] = []
        self.allow_context = True
        self.scope = INDEPENDENT
        self.bind_scope(scope)
        self._epoch: int | None = None
        self._source = ContextVar[WriteSource | None]("confirmed_write", default=None)

    def _reset_references(self) -> None:
        """更换会话范围或清空对话时，旧操作对象和待确认动作一起失效。"""
        self.context_key = object()
        self.topics = TopicMemory()
        self.focus: Focus | None = None
        self.related: Focus | None = None
        self.pending_action: PendingAction | None = None
        self.pending_is_latest = False

    def _owns_chat(self, db: Session, chat_id: str, scope: ChatScope) -> bool:
        chat = db.get(ChatSession, chat_id)
        return (
            chat is not None
            and chat.owner_id == self._user_id
            and chat_scope(db, self._user_id, chat_id) == scope
        )

    def bind_scope(self, scope: ChatScope) -> None:
        self._reset_references()
        self.pending_learning = None
        target = INDEPENDENT if self.temporary else scope
        if self.scope != target:
            # 原会话在数据库中已归入该专题时可保留原问答。其余切换必须隔离。
            chat_id = self.context.chat_id
            if chat_id and self._sessions:
                with self._transaction() as db:
                    same_chat = self._owns_chat(db, chat_id, target)
            else:
                same_chat = False
            if not same_chat:
                self.context.clear()
        self.scope = target
        self.board = (
            None
            if self.scope.independent or self._sessions is None
            else TaskBoard(self._sessions, self._user_id, self.scope)
        )

    def context_epoch(self) -> int:
        if self._sessions is None or self.temporary:
            return 0
        with self._transaction() as session:
            return claims.context_epoch(session, self._user_id)

    def sync_context(self) -> int:
        if self._sessions and not self.temporary:
            with self._transaction() as db:
                epoch = claims.context_epoch(db, self._user_id)
                if self.context.chat_id and not self._owns_chat(
                    db, self.context.chat_id, self.scope
                ):
                    self.clear_short_term()
        else:
            epoch = 0
        if self._epoch != epoch:
            if self.context.chat_id and not self.temporary:
                self.resume_chat(self.context.chat_id)
                return self._epoch
            self.clear_short_term()
            self._epoch = epoch
        return epoch

    def resume_chat(self, chat_id: str):
        """与历史列表分页无关。只读本账户、本会话、当前权限版本允许的部分。"""
        if self.temporary:
            return
        with self._transaction() as db:
            chat = db.get(ChatSession, chat_id)
            if not chat or chat.owner_id != self._user_id:
                raise LookupError("会话不可用")
            if chat_scope(db, self._user_id, chat_id) != self.scope:
                raise LookupError("会话归属已变化")
            self.clear_short_term()
            self._epoch = claims.context_epoch(db, self._user_id)
            self.context.chat_id = chat_id
            if saved := SavedQuery.restore(chat.last_query, self.scope, self._epoch):
                self.focus, self.related = saved.focus, saved.related
                self.topics = saved.topics
            row = db.get(ChatDigest, chat_id)
            if row and row.epoch == self._epoch:
                self.context.digest = Digest(json.loads(row.notes), row.covered, row.through_id)
            turns = db.scalars(
                select(ChatTurn)
                .where(
                    ChatTurn.session_id == chat_id,
                    ChatTurn.context_epoch == self._epoch,
                    ChatTurn.allow_context.is_(True),
                    ChatTurn.id > self.context.digest.through_id,
                )
                .order_by(ChatTurn.id)
            )
            for t in turns:
                self.context.add_turn(t.question, t.answer, t.id, created_at=t.created_at)

    def archived(self, saved):
        self.context.chat_id = saved.id
        if self.allow_context and self.context.history:
            self.context.history[-1].turn_id = saved.turn_id
            if saved.final_answer:
                self.context.history[-1].answer = saved.final_answer

    def archive_turn(
        self, history, chat_id, question, answer, *, interaction_id, epoch, notify, operation_ids=()
    ):
        """只有已落库的问答可交给桌面后台学习，归档失败即丢弃。"""
        job, self.pending_learning = self.pending_learning, None
        saved = history.append(
            chat_id,
            question,
            answer,
            interaction_id=interaction_id,
            operation_ids=operation_ids,
            epoch=epoch,
            scope=self.scope,
            allow_context=self.allow_context,
            last_query=self.query_snapshot(epoch),
            memory_refs=sorted(self.memory_refs),
            record_ids=tuple(self.new_record_ids),
        )
        self.archived(saved)
        if (
            job
            and self.background
            and self.allow_context
            and saved.turn_id
            and job.source.interaction == interaction_id
            and job.source.scope == saved.scope
            and job.source.epoch == epoch
            and question == job.question
            and answer == job.answer
        ):
            source = replace(job.source, chat_id=saved.id, turn_id=saved.turn_id)
            self.background.submit(replace(job, source=source))
        return saved

    def query_snapshot(self, epoch: int) -> str | None:
        if (
            self.temporary
            or epoch != self._epoch
            or (self.focus is None and self.topics == TopicMemory())
        ):
            return None
        return SavedQuery(
            scope=self.scope,
            epoch=epoch,
            focus=self.focus,
            related=self.related,
            topics=self.topics,
        ).model_dump_json()

    def _persist_digest(self, chat_id, previous, digest):
        with self._transaction() as db:
            chat = db.get(ChatSession, chat_id)
            row = db.get(ChatDigest, chat_id)
            if (
                not chat
                or chat.owner_id != self._user_id
                or claims.context_epoch(db, self._user_id) != self._epoch
                or (row.through_id if row else 0) != previous
            ):
                raise ValueError("会话或权限已变化")
            db.merge(
                ChatDigest(
                    session_id=chat_id,
                    epoch=self._epoch,
                    through_id=digest.through_id,
                    covered=digest.covered,
                    notes=json.dumps(digest.notes, ensure_ascii=False),
                )
            )

    def compose(
        self,
        messages,
        schemas=(),
        *,
        include=True,
        recent_only=False,
        selected_turns=None,
        before_last=None,
        today=None,
    ):
        self.sync_context()
        return self.context.compose(
            messages,
            schemas,
            persist=self._persist_digest,
            include=include,
            recent_only=recent_only,
            selected_turns=selected_turns,
            before_last=before_last,
            today=today,
        )

    def restore_turns(self, turns) -> None:
        self.sync_context()
        for turn in turns:
            if turn.context_epoch == self._epoch and turn.allow_context:
                self.context.add_turn(
                    turn.question, turn.answer, turn.id, created_at=turn.created_at
                )

    # 短期对话只包含成功的用户提问和最终回答。
    def get_messages(self) -> list[dict[str, str]]:
        self.sync_context()
        return self.context.get_messages()

    def add_turn(self, question: str, answer: str) -> None:
        if self._epoch is None:
            self.sync_context()
        self.context.add_turn(question, answer)

    def clear_short_term(self) -> None:
        self.pending_learning = None
        self._reset_references()
        self.context.clear()

    @property
    def pending_choice(self) -> PendingSelection | None:
        return self.pending_action if isinstance(self.pending_action, PendingSelection) else None

    @property
    def paused_tasks(self) -> PausedTasks | None:
        """桌面待办卡片只读取新增表单。"""
        return self.pending_action if isinstance(self.pending_action, PausedTasks) else None

    @property
    def turn_count(self) -> int:
        if self.context or self.context.digest.covered:
            self.sync_context()
        return len(self.context)

    # 每个长期记忆操作使用独立事务，等待用户确认和调用模型时无需持有连接。
    def _transaction(self) -> AbstractContextManager[Session]:
        if self._sessions is None:
            raise RuntimeError("未连接数据库，当前只能使用短期记忆")
        return self._sessions.begin()

    def get_profile(self) -> UserProfile | None:
        with self._transaction() as session:
            user = session.get(User, self._user_id)
            return _snapshot(user) if user is not None else None

    def set_basic_profile(self, name: str, major: str | None, grade: int | None) -> UserProfile:
        """本地 /profile 命令明确设置三项，允许清空专业或年级。"""
        self._require_writable()
        with self._transaction() as session:
            user = profiles.save_profile(session, self._user_id, name, major, grade)
            return _snapshot(user)

    def update_profile(self, **changes) -> UserProfile:
        """只应用提议中已确认的字段，未提供的字段保持原值。"""
        self._require_writable()
        with self._transaction() as session:
            user = profiles.update_profile(
                session, self._user_id, source=self._source.get(), **changes
            )
            return _snapshot(user)

    def save_record(
        self,
        kind,
        title,
        content,
        *,
        epoch,
        scope,
        previous,
        category=None,
        scene="general",
        interaction=None,
    ):
        from app.memory.records import save

        self._require_writable()
        with self._transaction() as db:
            if epoch != claims.context_epoch(db, self._user_id):
                raise claims.StaleClaim("记忆已变化。")
            record = save(
                db,
                self._user_id,
                kind,
                title,
                content,
                scope=scope,
                previous=previous,
                category=category,
                scene=scene,
                interaction=interaction,
            )
        self.new_record_ids.append(record.id)

    def has_personal_data(self) -> bool:
        with self._transaction() as db:
            return db.get(User, self._user_id) is not None or any(
                db.scalar(select(select(table).where(table.owner_id == self._user_id).exists()))
                for table in (PortraitEntry, MemoryJob, MemoryProposal, MemoryRecordRow)
            )

    def delete_profile(self) -> None:
        """删除本人的资料，数据库外键会同时删除关联偏好。"""
        self._require_writable()
        with self._transaction() as session:
            user = session.get(User, self._user_id)
            removed = session.execute(
                delete(PortraitEntry).where(PortraitEntry.owner_id == self._user_id)
            )
            pending = session.execute(delete(MemoryJob).where(MemoryJob.owner_id == self._user_id))
            if user is not None:
                session.delete(user)
            records = session.execute(
                delete(MemoryRecordRow).where(MemoryRecordRow.owner_id == self._user_id)
            )
            proposals = session.execute(
                delete(MemoryProposal).where(MemoryProposal.owner_id == self._user_id)
            )
            if user is not None or any(r.rowcount for r in (removed, pending, records, proposals)):
                claims.invalidate_context(session, self._user_id)

    def get_preferences(self, day: date | None = None) -> profiles.StudySettings:
        with self._transaction() as session:
            return profiles.get_preferences(session, self._user_id, day)

    def get_stored_preferences(self, day: date | None) -> profiles.StudySettings:
        """只读指定范围的原始记录，供保存前对比。"""
        with self._transaction() as session:
            return profiles.get_stored_preferences(session, self._user_id, day)

    def set_preferences(
        self,
        *,
        only_on: date | None = None,
        study_end: time | None = None,
        focus_minutes: int | None = None,
        break_minutes: int | None = None,
    ) -> profiles.StudySettings:
        self._require_writable()
        with self._transaction() as session:
            # 首次保存偏好时创建占位账户。写入失败时两步一起回滚。
            if session.get(User, self._user_id) is None:
                profiles.save_profile(session, self._user_id, "我")
            profiles.set_preferences(
                session,
                self._user_id,
                only_on=only_on,
                study_end=study_end,
                focus_minutes=focus_minutes,
                break_minutes=break_minutes,
                source=self._source.get(),
            )
            return profiles.get_preferences(session, self._user_id, only_on)

    def clear_preferences(self, only_on: date | None = None) -> profiles.StudySettings:
        """清除一个范围后返回仍然生效的偏好，例如当天例外移除后的长期值。"""
        self._require_writable()
        with self._transaction() as session:
            profiles.clear_preferences(session, self._user_id, only_on)
            return profiles.get_preferences(session, self._user_id, only_on)

    def _require_writable(self) -> None:
        if self.temporary:
            raise PermissionError("临时对话不会修改个人记忆。请在普通对话中设置。")

    @contextmanager
    def confirmed_write(self, interaction_id: str, epoch: int, previous, fields):
        """只在实际提交时使用本轮来源。等待用户确认期间不占用数据库连接。"""
        self._require_writable()
        source = WriteSource("chat", interaction_id, claims.snapshot(previous, fields), epoch)
        token = self._source.set(source)
        try:
            yield
        finally:
            self._source.reset(token)

    def can_request_sharing(self, fields: tuple[str, ...], day: date | None, epoch: int) -> bool:
        """允许弹窗仍需本人同意。权限变更后，本轮缓存也失效。"""
        if self.temporary:
            return False
        with self._transaction() as db:
            return epoch == claims.context_epoch(db, self._user_id) and claims.can_share(
                db, self._user_id, fields, day
            )

    def list_claims(self) -> list[MemoryClaim]:
        with self._transaction() as db:
            return claims.list_claims(db, self._user_id)

    def source_question(self, claim: MemoryClaim | MemoryItem, source_id: str) -> str | None:
        """本机主动展开时才取用户原话。来源编号本身不能授予读取权限。"""
        if isinstance(claim, MemoryItem):
            if not self.long_term:
                return None
            claim = self.long_term.resolve(claim)
            if isinstance(claim, PortraitEntry):
                return self.portrait.original(claim, source_id)
        with self._transaction() as db:
            row = claims.checked_claim(db, self._user_id, claim)
            return db.scalar(
                select(ChatTurn.question)
                .join(ChatSession, ChatSession.id == ChatTurn.session_id)
                .join(MemorySource, MemorySource.turn_id == ChatTurn.id)
                .join(MemoryRevision, MemoryRevision.source_id == MemorySource.id)
                .where(
                    ChatSession.owner_id == self._user_id,
                    MemorySource.owner_id == self._user_id,
                    MemorySource.origin == "chat",
                    MemorySource.id == source_id,
                    MemoryRevision.claim_id == row.id,
                )
            )

    def set_policy(self, claim: MemoryClaim, policy: SharePolicy) -> None:
        self._require_writable()
        policy = SharePolicy(policy)
        with self._transaction() as db:
            row = claims.checked_claim(db, self._user_id, claim)
            if row.policy != policy:
                row.policy = policy
                if policy == SharePolicy.LOCAL:
                    row.core_version = None
                    claims.invalidate_context(db, self._user_id)

    def correct(self, claim: MemoryClaim | MemoryItem, value: str | int) -> None:
        self._require_writable()
        if isinstance(claim, MemoryItem):
            claim = self.long_term.resolve(claim)
            if isinstance(claim, PortraitEntry):
                self.portrait.edit(
                    previous=claim,
                    scene=claim.scene,
                    category=claim.category,
                    value=str(value),
                    scope=claim.scope,
                    local_only=claim.local_only,
                )
                return
        with self._transaction() as db:
            row = claims.checked_claim(db, self._user_id, claim)
            change = {row.field: value}
            source = WriteSource("correction")
            if row.field in PROFILE_FIELDS:
                parsed = ProfileMemory.model_validate(change).model_dump(exclude_none=True)
                if parsed.get("name") == "我":
                    raise ValueError("请使用具体称呼")
                profiles.update_profile(db, self._user_id, **parsed, source=source)
            else:
                parsed = StudyPreferences.model_validate(change).model_dump(exclude_none=True)
                if "study_end" in parsed:
                    parsed["study_end"] = time.fromisoformat(parsed["study_end"])
                profiles.set_preferences(
                    db, self._user_id, only_on=claim.only_on, **parsed, source=source
                )

    def forget(self, claim: MemoryClaim | MemoryItem) -> None:
        self._require_writable()
        if isinstance(claim, MemoryItem):
            claim = self.long_term.resolve(claim)
            if isinstance(claim, PortraitEntry):
                self.portrait.forget(claim)
                return
        with self._transaction() as db:
            claims.forget(db, self._user_id, claim)
