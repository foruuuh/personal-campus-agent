"""按业务用途提供历史、待办和记忆操作。权限与版本核对继续由领域层执行。"""

from dataclasses import fields
from datetime import date, timedelta
from functools import wraps

from sqlalchemy.exc import SQLAlchemyError

from app.db.history import ChatScope, History
from app.memory import MemoryManager, records
from app.services.contracts import (
    Evidence, Overview, OverviewTask, PortraitItem, StorageError, TaskConflict,
)
from app.tools.tasks import quick_list


def storage(fn):
    @wraps(fn)
    def invoke(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except SQLAlchemyError:
            raise StorageError("无法读写本机资料。") from None

    return invoke


class HistoryService:
    def __init__(self, history: History):
        self._history = history

    @storage
    def topics(self):
        return self._history.topics()

    @storage
    def create_topic(self, name):
        return self._history.create_topic(name)

    @storage
    def list_chats(self):
        return self._history.list_chats()

    @storage
    def read(self, chat_id, *, before=None):
        return self._history.read(chat_id, before=before)

    @storage
    def dependencies(self, chat_id):
        return self._history.linked_claim_count(chat_id), self._history.linked_task_count(chat_id)

    @storage
    def delete(self, chat_id):
        self._history.delete(chat_id)


class TaskService:
    def __init__(self, board):
        self._board = board
        self.scope = board.scope

    @storage
    def list_tasks(self, topic_id=-1, status="active"):
        return [
            t
            for t in self._board.tasks(include_closed=True)
            if (topic_id == -1 or t.data.topic_id == topic_id)
            and (status == "all" or (status == "active" and t.active) or t.data.status == status)
        ]

    @storage
    def revisions(self, task_id):
        return self._board.revisions(task_id)

    @storage
    def save(self, data, *, previous=None):
        return self._board.save(data, previous=previous)

    @storage
    def complete(self, key, version):
        current = next((t for t in self._board.tasks() if t.id == key), None)
        if current is None or current.version != version:
            raise TaskConflict("待办已变化，请先在「待办」核对最新进展。")
        return self._board.save(
            current.data.model_copy(update={"status": "done"}), previous=current
        )

    @storage
    def cancel_tasks(self, tasks):
        return self._board.cancel_tasks(tasks)

    @storage
    def read_source(self, task, confirm, *, current_chat):
        return self._board.read_source(task, confirm, for_model=False, current_chat=current_chat)


class PortraitService:
    def __init__(self, store, history):
        self._store = store
        self._history = history

    def topics(self):
        return self._history.topics()

    @storage
    def entries(self):
        return [
            PortraitItem(**{f.name: getattr(row, f.name) for f in fields(PortraitItem)})
            for row in self._store.entries()
        ]

    @storage
    def sources(self, entry):
        return [
            (Evidence(e.interaction_id, e.created_at, e.origin, e.turn_id), chat)
            for e, chat in self._store.sources(entry)
        ]

    @storage
    def original(self, entry, source_id):
        return self._store.original(entry, source_id)

    @storage
    def edit(self, *, scene, category, value, scope, local_only, previous):
        return self._store.edit(
            scene=scene,
            category=category,
            value=value,
            scope=scope,
            local_only=local_only,
            previous=previous,
        )

    @storage
    def disabled(self):
        return self._store.disabled()

    @storage
    def set_learning(self, key, enabled):
        self._store.set_learning(key, enabled)

    @storage
    def forget(self, entry):
        self._store.forget(entry)


class LongTermService:
    def __init__(self, store):
        self._store = store

    @storage
    def list(self):
        return self._store.list()

    @storage
    def options(self):
        return self._store.options()

    @storage
    def configure(self, selected, settings, *, expected_epoch):
        self._store.configure(selected, settings, expected_epoch=expected_epoch)


class PersonalRecords:
    def __init__(self, sessions, owner):
        self.sessions, self.owner = sessions, owner

    @storage
    def list(self):
        with self.sessions() as db:
            return records.list_records(db, self.owner)

    @storage
    def save(self, kind, title, content, *, day=None, previous=None, local_only=False):
        with self.sessions.begin() as db:
            records.save(
                db,
                self.owner,
                kind,
                title,
                content,
                day=day,
                previous=previous,
                local_only=local_only,
            )

    @storage
    def forget(self, item):
        with self.sessions.begin() as db:
            records.forget(db, self.owner, item)

    @storage
    def original(self, item):
        with self.sessions() as db:
            return records.original(db, self.owner, item)

    @storage
    def review(self, item, accept):
        with self.sessions.begin() as db:
            records.review(db, self.owner, item, accept)


class SessionService:
    """每个聊天页一个实例。短期上下文和未决操作永远不在不同页面之间共享。"""

    def __init__(self, app, scope: ChatScope, *, temporary=False, personal_mode=True):
        self._app = app
        self._history = app._history
        self._notices = app.notices
        self._chat_id = None
        self._memory = MemoryManager(
            app._sessions,
            user_id=app.owner,
            temporary=temporary,
            scope=scope,
            personal_mode=personal_mode,
            background=app._background,
        )
        self.temporary = temporary
        self.board = TaskService(self._memory.board) if self._memory.board else None
        self.portrait = (
            PortraitService(self._memory.portrait, app.history) if not temporary else None
        )
        self.records = PersonalRecords(app._sessions, app.owner) if not temporary else None
        self.long_term = app.long_term if not temporary else None
        self.background = app.learning if not temporary else None

    @storage
    def overview(self):
        """仅主聊天读取本机概览。没有模型、校园网络或登录操作。"""
        if self.temporary or not self.scope.main:
            return None
        profile = self._memory.get_profile()
        today = date.today()
        tasks = self.board.list_tasks()
        due_today = {t.id for t in tasks if t.data.due and t.data.due[:10] == today.isoformat()}

        tomorrow = (today + timedelta(days=1)).isoformat()

        def when(t):
            due = t.data.due
            if not due:
                return "待安排"
            if t.overdue(today):
                return "已逾期"
            if t.id in due_today:
                return due[11:] or "今天"
            if due[:10] == tomorrow:
                return "明天"
            day = date.fromisoformat(due[:10])
            if 1 < (day - today).days <= 7:
                prefix = "周" if day.weekday() > today.weekday() else "下周"
                return prefix + "一二三四五六日"[day.weekday()]
            return due[:10].removeprefix(f"{today.year}-").replace("-", "/")

        upcoming = sorted(tasks, key=lambda t: (t.id not in due_today, t.data.due or "9999", t.id))
        unread, recommended = self._notices.overview_counts()
        return Overview(
            profile.name if profile else "同学",
            tuple(OverviewTask(t.id, t.data.title, when(t)) for t in upcoming[:3]),
            len(due_today),
            sum(1 for t in tasks if t.data.due and t.data.due.startswith(tomorrow)),
            unread,
            recommended,
        )

    def notice_previews(self, links):
        if self.temporary:
            return ()
        return self._notices.previews(links)

    @property
    def scope(self):
        return self._memory.scope

    @property
    def turn_count(self):
        return self._memory.turn_count

    @property
    def covered(self):
        return self._memory.context.digest.covered

    @storage
    def assign_topic(self, topic_id):
        if not self.scope.independent or self.temporary:
            raise ValueError("当前会话不可归入专题。")
        if self._chat_id:
            self._history.assign_topic(self._chat_id, topic_id)
        self._memory.bind_scope(ChatScope(topic_id=topic_id))
        self.board = TaskService(self._memory.board)
        return self.scope

    @storage
    def resume_chat(self, chat_id):
        if self.temporary:
            raise ValueError("临时对话不可加载历史。")
        self._memory.resume_chat(chat_id)
        self._chat_id = chat_id

    @storage
    def restore_turns(self, turns):
        self._memory.restore_turns(turns)

    def clear_short_term(self):
        self._memory.clear_short_term()

    @storage
    def context_epoch(self):
        return self._memory.context_epoch()

    @storage
    def list_claims(self):
        return self._memory.list_claims()

    @storage
    def correct(self, claim, value):
        self._memory.correct(claim, value)

    @storage
    def forget(self, claim):
        self._memory.forget(claim)

    @storage
    def source_question(self, claim, source):
        return self._memory.source_question(claim, source)

    @storage
    def set_policy(self, claim, policy):
        self._memory.set_policy(claim, policy)

    def turn(
        self,
        question: str,
        *,
        local: bool = False,
        recall: bool = True,
        extract: bool = True,
        archive: bool = True,
        stream: bool = True,
        task_cards: bool = True,
        live_services: bool = True,
        allow_mcp: bool | None = None,
        read_only: bool = False,
    ):
        from app.services.chat import ChatRun

        question = question.strip()
        if read_only and question.startswith("/"):
            raise ValueError("本地命令无法自动续接。")
        if local and self.board and (period := quick_list(question)):
            question = "/tasks " + period
        if not question or (local and not question.startswith("/")):
            raise ValueError("本地模式只能使用命令。可在偏好设置切换模型，或输入 /help。")
        return ChatRun(
            self,
            question,
            recall=recall,
            extract=extract,
            archive=archive,
            stream=stream,
            task_cards=task_cards,
            live_services=live_services,
            allow_mcp=allow_mcp,
            read_only=read_only,
        )
