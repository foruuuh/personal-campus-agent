"""一次提问使用一套工具。用户身份、日期和确认入口都由本机提供。"""

import logging
from collections.abc import Callable
from datetime import date, time
from typing import Literal
from uuid import uuid4

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from app.db.claims import StaleClaim
from app.db.portrait import CATEGORIES, SCENES, Learning, display, slot_for
from app.memory import MemoryManager
from app.memory.decisions import resolve_decision
from app.memory.evidence import grounded_value
from app.memory.intent import skip_extraction
from app.memory.portrait import memory_rows
from app.memory.recall import MemoryStatus, RecallPlan
from app.memory.receipts import LABELS, MemoryResult, WriteReceipt, WriteStatus, preview_fields
from app.memory.schemas import (
    PREFERENCES,
    PROFILE_FIELDS,
    Dimension,
    FieldDecision,
    MemoryKind,
    MemorySchema,
    MemorySearch,
    Observation,
    PreferenceField,
    PreferenceScope,
    ProfileField,
    ProfileMemory,
    ProfileText,
    Scene,
    StudyPreferences,
)
from app.runtime.permissions import PermissionManager
from app.runtime.state import RunState
from app.runtime.working_memory import WorkingMemory
from app.tools.executor import AgentLoopError, UnknownToolError
from app.tools.registry import Tool, ToolRegistry
from app.tools.result import ToolResult

logger = logging.getLogger("campus.trace")


class ProfileQuery(MemorySchema):
    fields: list[ProfileField] = Field(min_length=1, max_length=len(PROFILE_FIELDS))


class ProfileUpdate(ProfileMemory):
    pass


class PreferenceQuery(PreferenceScope):
    fields: list[PreferenceField] = Field(min_length=1, max_length=len(PREFERENCES))


class PreferenceUpdate(StudyPreferences, PreferenceScope):
    value_evidence: dict[PreferenceField, ProfileText] = Field(
        default_factory=dict, description="原话有多个数值时，逐字段摘录对应的单个数值与单位"
    )


class PortraitUpdate(MemorySchema):
    scene: Scene = "general"
    category: Literal[Dimension, "fact", "episode"] = "fact"
    value: str = Field(min_length=1, max_length=500)
    title: str | None = Field(default=None, min_length=1, max_length=80)
    replaces: int | None = Field(
        default=None, ge=1, description="同一事项更新填原 ref"
    )
    scope: Literal["global", "topic"] | None = Field(
        default=None, description="默认全局，替换自动继承原范围"
    )


class GlobalPortraitUpdate(PortraitUpdate):
    scope: Literal["global"] = "global"


_EXPLICIT = FieldDecision(missing="ADD", different="UPDATE")
_MEMORY_TOOLS = (
    "get_user_profile",
    "get_study_preferences",
    "search_memories",
    "propose_profile_update",
    "propose_preference_update",
    "propose_portrait_update",
)
_WRITES = {name for name in _MEMORY_TOOLS if name.startswith("propose_")}


class MemoryTurn:
    """一次提问共享授权和已查询字段。下一次提问重新创建，不跨轮复用。"""

    def __init__(
        self,
        memory: MemoryManager,
        *,
        today: date,
        confirm: Callable[[str], bool],
        notify: Callable[[str], None],
        interaction_id: str | None = None,
        run: RunState | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ):
        self.memory = memory
        # 独立创建工具时也先同步会话版本，再捕获查询引用和授权范围。
        self._epoch = memory.sync_context()
        memory.memory_refs.clear()
        memory.new_record_ids.clear()
        self.selector = None
        self.selected_records = None
        self.record_refs: dict[tuple[str, int], int] = {}
        self.working = WorkingMemory(
            memory.focus, memory.related, topics=memory.topics.model_copy(deep=True)
        )
        if run and interaction_id is not None and interaction_id != run.run_id:
            raise ValueError("对话编号与本轮状态不一致")
        self.interaction_id = run.run_id if run else interaction_id or uuid4().hex
        self.today = today
        context_key = memory.context_key
        self.permissions = PermissionManager(
            confirm,
            personal_mode=memory.personal_mode,
            current=lambda: (
                memory.context_key is context_key and memory.context_epoch() == self._epoch
            ),
            check_cancelled=check_cancelled,
        )
        self.notify = notify
        self._prepared = False
        self._isolate_history = False
        self._memory_unavailable = False
        self.explicit_write = False
        self.auto_recall = False
        self.question = ""
        self._no_portrait = False
        self.tools = ToolRegistry(self.permissions, run=run or RunState(self.interaction_id))
        self._register_tools()
        self.status: MemoryStatus | None = None  # 尚未查询
        self._receipts: dict[tuple[str, date | None], WriteReceipt] = {}
        self._profile: dict = {}
        self._preferences: dict[date | None, dict] = {}
        if memory.temporary:
            self.status = MemoryStatus.DECLINED
            self.tools.restrict_to()

    @property
    def _blocked(self) -> bool:
        return self.status in (MemoryStatus.DECLINED, MemoryStatus.ERROR)

    @property
    def use_history(self):
        # 长期提取器可以拒绝学习，但不控制本轮问答和操作引用。
        return self.memory.temporary or (not self._blocked and not self._isolate_history)

    @property
    def epoch(self):
        return self._epoch

    def use_local_data(self) -> None:
        """运行记录只显示工具名。个人模式下，最终问答照常进入本会话。"""
        self.tools.hide_details()
        if not self.memory.personal_mode:
            self.memory.allow_context = False

    @property
    def can_personalize(self):
        return bool(
            self.memory.portrait
            and not self._blocked
            and not self._memory_unavailable
            and not self._no_portrait
        )

    def recall_exclusions(self):
        return set(self._profile) | {k for group in self._preferences.values() for k in group}

    def decline_portrait(self):
        self._no_portrait = True
        self.memory.allow_context = False
        self._decline()

    def _decline(self) -> None:
        self.status = MemoryStatus.DECLINED
        self.tools.disable(*_MEMORY_TOOLS)
        logger.info("[Memory] DECLINED · 本轮不再使用记忆")

    def _approve(self, action: str, message: str) -> bool:
        if self._blocked:
            return False
        if not self.permissions.approve(action, message):
            if action.endswith(".write") and not self.permissions.current():
                self.status = MemoryStatus.ERROR
                self.notify("资料或权限已变化，请重新核对后再保存。")
                return False
            self._decline()
            self.notify("已取消，本轮不再请求个人记忆授权。")
            return False
        return True

    def _fetch_missing(self, plan: RecallPlan) -> tuple[dict, dict]:
        """读取待预览的字段。在整批读取成功并获得授权前，不更新共享缓存。"""
        new_profile = {}
        new_prefs = {}
        cached_prefs = self._preferences.get(plan.day, {})

        missing = [key for key in plan.profile if key not in self._profile]
        if missing:
            user = self.memory.get_profile()
            new_profile = {key: getattr(user, key, None) for key in missing}
            if new_profile.get("name") == "我":  # 本地占位符
                new_profile["name"] = None

        missing = [key for key in plan.preferences if key not in cached_prefs]
        if missing:
            prefs = self.memory.get_preferences(plan.day)
            new_prefs = {key: getattr(prefs, key) for key in missing}
            if new_prefs.get("study_end") is not None:
                new_prefs["study_end"] = new_prefs["study_end"].strftime("%H:%M")
        return new_profile, new_prefs

    def _read(self, plan: RecallPlan) -> dict:
        """只为新增的字段请求授权。"""
        if self._blocked:
            return {}
        fields = (*plan.profile, *plan.preferences)

        def allowed() -> bool:
            if self.memory.can_request_sharing(fields, plan.day, self._epoch):
                return True
            self._decline()
            restriction = "本机共享权限限制了本次查询。请在「个人记忆」中核对。"
            self.notify(restriction)
            return False

        try:
            if not allowed():
                return {}
            new_profile, new_prefs = self._fetch_missing(plan)
        except SQLAlchemyError as exc:
            self.status = MemoryStatus.ERROR
            self.tools.restrict_to()
            logger.info("[Memory] ERROR · 本地读取失败")
            raise AgentLoopError("暂时无法读取本地记忆，请稍后再试。") from exc

        preview = []
        core = (
            self.memory.long_term.core_fields(plan.day, self.epoch)
            if self.auto_recall and self.memory.long_term
            else set()
        )
        ask_profile = {k: v for k, v in new_profile.items() if k not in core}
        ask_prefs = {k: v for k, v in new_prefs.items() if k not in core}
        if any(value is not None for value in ask_profile.values()):
            preview.append(f"个人资料 · {preview_fields(ask_profile)}")
        if any(value is not None for value in ask_prefs.values()):
            preview.append(f"学习偏好（{plan.day or '长期'}） · {preview_fields(ask_prefs)}")
        if core.intersection(fields):
            self.tools.hide_details()
        if preview:
            if not self._approve("memory.read", "将向模型发送" + "；".join(preview)):
                return {}
            # 确认弹窗等待期间，其他窗口可能已更正、遗忘或收紧权限。
            if not allowed():
                return {}
            self.use_local_data()

        for key in fields:
            self.memory.memory_refs.add(f"field:{key}:global")
            if plan.day and key in plan.preferences:
                self.memory.memory_refs.add(f"field:{key}:{plan.day}")
        self._profile.update(new_profile)
        cached_prefs = self._preferences.setdefault(plan.day, {})
        cached_prefs.update(new_prefs)
        result = {}
        if plan.profile:
            result["profile"] = {key: self._profile[key] for key in plan.profile}
        if plan.preferences:
            result["preferences"] = {key: cached_prefs[key] for key in plan.preferences}
            result["scope"] = plan.day.isoformat() if plan.day else "长期"
        # 日期只是查询范围。休息 0 分钟是有效偏好，只有 None 代表未设置。
        count = sum(
            value is not None
            for group in ("profile", "preferences")
            for value in result.get(group, {}).values()
        )
        self.status = MemoryStatus.FOUND if count else MemoryStatus.NOT_SET
        return result

    def prepare_messages(self, messages: list[dict], *, auto_recall: bool = True) -> list[dict]:
        """只在进入 Agent Loop 前调用一次。最后一条消息是当前用户问题。"""
        if self._prepared:
            # 已注入资料的消息也带有 user 角色，不能把它再次交给提取请求。
            raise RuntimeError("本轮消息已准备，请复用已有上下文或为新问题创建 MemoryTurn")
        if not messages or messages[-1].get("role") != "user":
            raise ValueError("记忆处理需要以本轮用户消息结尾")
        question = messages[-1]["content"]
        self._prepared = True
        self.auto_recall = auto_recall
        self.question = question
        if self.memory.temporary:
            if messages[0]["role"] == "system":
                instruction = "\n临时对话仅使用本会话内容，不读写个人记忆。"
                return [
                    {**messages[0], "content": messages[0]["content"] + instruction},
                    *messages[1:],
                ]
            return messages
        if skip_extraction(question):
            self.skip_memory(None)
        return messages

    @property
    def can_learn(self):
        return (
            self.can_personalize
            and self.memory.allow_context
            and not self.explicit_write
            and not any(e.name in _WRITES for e in self.tools.executions)
            and not self._receipts
        )

    def skip_memory(self, _):
        self._memory_unavailable = True
        self._isolate_history = True
        self.memory.allow_context = False
        # 不允许同批后续工具通过上次的序号、草稿或话题继续引用旧对象。
        self.working.clear()
        self.memory.pending_is_latest = False
        self.tools.disable(
            *_MEMORY_TOOLS, "recall_operations", "reopen_task_draft", "resolve_task_target"
        )
        return {
            "status": "skipped",
            "detail": "本轮不再读写个人记忆，不加入后续对话上下文。不会删除已归档的聊天。",
        }

    def search(self, args: MemorySearch) -> dict:
        data = memory_rows(self, args.query, args, 1000)
        if not self.can_personalize:
            return {"status": "skipped"}
        return {"status": "ok" if data else "not_set", "items": data}

    def _propose_record(self, args: PortraitUpdate):
        topic = self.memory.scope.topic_id
        scope = topic if args.scope == "topic" else 0
        previous = None
        if args.replaces:
            previous = next(
                (
                    r
                    for r in self.memory.long_term.records(topic or 0, self.epoch)
                    if self.record_refs.get((r.series, r.version)) == args.replaces
                ),
                None,
            )
            if not previous:
                return {"error": "没有对应的当前版本，请先检索相关记忆。"}
            if args.scope and scope != previous.scope:
                return {"error": "替换保留原记忆的范围，请省略 scope。"}
            scope = previous.scope
            if previous.content == args.value and (not args.title or args.title == previous.title):
                self._receipts["portrait", None] = WriteReceipt("个人记忆", "unchanged")
                self.tools.disable("propose_portrait_update")
                return {"status": "unchanged"}
        elif args.category in CATEGORIES:
            if args.category in self.memory.portrait.disabled():
                return {"status": "skipped", "reason": "此类画像已停用"}
            try:
                existing = self.memory.portrait.read_slot(
                    scope, args.scene, slot_for(args.category, args.value)
                )
            except ValueError as exc:
                return {"error": str(exc)}
            if existing:
                if existing.local_only:
                    return {"status": "skipped"}
                self._receipts["portrait", None] = WriteReceipt("个人画像", "unchanged")
                self.tools.disable("propose_portrait_update")
                return {"status": "unchanged"}
        kind = previous.kind if previous else ("episode" if args.category == "episode" else "fact")
        title = args.title or (
            previous.title
            if previous
            else CATEGORIES.get(args.category, args.value.strip().partition("\n")[0][:32])
        )
        label = "经历与决定" if kind == "episode" else "事实与进展"
        prompt = f"{'更新' if previous else '保存'}{label} · {'当前专题' if scope else '全局'}\n{title} · {args.value}"
        if previous:
            prompt += f"\n原记录 · {previous.title} · {previous.content}"
        self.tools.disable("propose_portrait_update")
        if not self._approve("portrait.write", prompt):
            status = "cancelled"
        else:
            try:
                self.memory.save_record(
                    kind,
                    title,
                    args.value,
                    epoch=self.epoch,
                    scope=scope,
                    previous=previous,
                    category=args.category,
                    scene=args.scene,
                    interaction=self.interaction_id,
                )
                status = "saved"
            except (ValueError, SQLAlchemyError):
                status = "failed"
        self._receipts["portrait", None] = WriteReceipt(label, status)
        return {"status": status}

    def propose_portrait(self, args: PortraitUpdate) -> dict:
        self.explicit_write = True
        if not self.can_personalize or ("portrait", None) in self._receipts:
            return {"status": "skipped"}
        if args.scope == "topic" and not self.memory.scope.topic_id:
            return {"error": "当前不在专题会话。"}
        if args.category != "preference":
            return self._propose_record(args)
        if args.replaces:
            return {"error": "协作方式使用场景与偏好值，不替换其他事实。"}
        try:
            slot = slot_for(args.category, args.value)
        except ValueError as exc:
            return {"error": str(exc)}
        if args.category in self.memory.portrait.disabled():
            return {"status": "skipped", "reason": "此类画像已停用"}
        local_scope = self.memory.scope.topic_id if args.scope == "topic" else 0
        previous = self.memory.portrait.read_slot(local_scope, args.scene, slot)
        if previous and (previous.local_only or previous.basis in ("confirmed", "corrected")):
            return {"status": "skipped", "reason": "该项由本人在「个人记忆 → 关于我」管理。"}
        label = CATEGORIES[args.category]
        if previous and previous.value == args.value and previous.basis == "explicit":
            self._receipts["portrait", None] = WriteReceipt("个人画像", "unchanged")
            self.tools.disable("propose_portrait_update")
            return {"status": "unchanged"}
        scope = "当前专题" if args.scope == "topic" else "全局"
        self.tools.disable("propose_portrait_update")
        prompt = f"保存到「关于我」 · {label} · {SCENES[args.scene]} · {scope} · {display(args)}"
        if previous and previous.value != args.value:
            prompt += f"（原值 {display(previous)}）"
        if not self._approve("portrait.write", prompt):
            status = "cancelled"
        else:
            signal = Observation(
                **args.model_dump(exclude={"scene", "title", "replaces"}, exclude_none=True),
                subject="self",
                basis="explicit",
                evidence=self.question[:240] if len(self.question) >= 2 else "本人确认",
            )
            batch = Learning(
                args.scene, (signal,), self.interaction_id, self.epoch, self.memory.scope.topic_id
            )
            try:
                changes = self.memory.portrait.save_confirmed(batch, previous)
            except (ValueError, SQLAlchemyError):
                changes = []
            status = "saved" if changes else "failed"
            if changes:
                self.notify("本机已保存个人画像。")
        self._receipts["portrait", None] = WriteReceipt("个人画像", status, (label,))
        return {"status": status}

    def _record_write(
        self,
        kind: MemoryKind,
        status: WriteStatus,
        day: date | None = None,
        *,
        saved: dict | None = None,
    ) -> dict:
        """模型工具和本地补充写入共用回执，同一类别和日期本轮只处理一次。"""
        label = "个人资料" if kind == "profile" else "长期学习偏好"
        if day is not None:
            label = f"{day} 的学习偏好"
        fields = tuple(LABELS[key] for key in saved) if saved else ()
        self._receipts[kind, day] = WriteReceipt(label, status, fields)
        return {"status": status}

    @property
    def result(self) -> MemoryResult:
        return MemoryResult(receipts=tuple(self._receipts.values()))

    @property
    def write_summary(self) -> str:
        return self.result.write_summary

    @property
    def can_preview(self) -> bool:
        return self.memory.temporary or not self._receipts

    def respond(self, generate: Callable[[], str]) -> str:
        try:
            answer = generate()
        except UnknownToolError:
            if not self._receipts:
                raise
            message = "模型请求了未注册的工具，本轮剩余操作已停止。"
            return self.write_summary + message
        if self.tools.local_reply is not None:
            # 任务已由本机提交或拒绝。不要在结束本轮后再次弹出记忆提议。
            return self.tools.local_reply
        return self.finalize_reply(answer)

    def finalize_reply(self, answer: str) -> str:
        """不改写聊天正文，保存回执只由本机实际操作生成。"""
        return self.result.reply(answer, statement_only=False)

    def _changes(self, current, proposed: dict) -> tuple[dict, str, bool]:
        """本地选择分支。只有 ADD 和 UPDATE 的内容可以进入授权预览。"""
        changes, preview = {}, []
        unchanged = True
        for key, value in proposed.items():
            decision = resolve_decision(key, value, getattr(current, key, None), _EXPLICIT)
            unchanged = unchanged and decision.unchanged
            if decision.action not in ("ADD", "UPDATE"):
                continue
            changes[key] = value
            item = preview_fields({key: value})
            if decision.previous is not None:
                previous = preview_fields({key: decision.previous}).removeprefix(LABELS[key] + " ")
                item += f"（原值 {previous}）"
            preview.append(item)
        return changes, "、".join(preview), unchanged

    def profile(self, args: ProfileQuery) -> dict:
        if self._memory_unavailable:
            return {"status": "skipped", "reason": "本轮不使用个人记忆"}
        data = self._read(RecallPlan(profile=tuple(args.fields)))
        if self.status is MemoryStatus.FOUND:
            return {"status": self.status, **data["profile"]}
        return {"status": self.status}

    def _preview_preferences(self, queries):
        if self._blocked or not self.memory.long_term or self._memory_unavailable:
            return
        grouped = {}
        try:
            for query in queries:
                day = query.resolve(self.today)
                grouped.setdefault(day, {}).update(dict.fromkeys(query.fields))
        except (ValueError, OverflowError):
            return
        pending = {}
        lines = []
        for day, fields in grouped.items():
            if not self.memory.can_request_sharing(tuple(fields), day, self.epoch):
                self._decline()
                return
            _, data = self._fetch_missing(RecallPlan(preferences=tuple(fields), day=day))
            pending[day] = data
            core = self.memory.long_term.core_fields(day, self.epoch) if self.auto_recall else set()
            visible = {k: v for k, v in data.items() if k not in core and v is not None}
            if visible:
                lines.append(f"学习偏好（{day or '长期'}） · {preview_fields(visible)}")
        if lines and not self._approve("memory.read", "将向模型发送" + "；".join(lines)):
            return
        if self.permissions.current():
            if lines:
                self.use_local_data()
            else:
                self.tools.hide_details()
            for day, data in pending.items():
                self._preferences.setdefault(day, {}).update(data)

    def preferences(self, args: PreferenceQuery) -> dict:
        if self._memory_unavailable:
            return {"status": "skipped", "reason": "本轮不使用个人记忆"}
        if self._blocked:
            return {"status": self.status}
        try:
            day = args.resolve(self.today)
        except (ValueError, OverflowError):
            return {"error": "范围请用长期、今天、明天或 YYYY-MM-DD"}
        data = self._read(RecallPlan(preferences=tuple(args.fields), day=day))
        if self.status is MemoryStatus.FOUND:
            return {"status": self.status, **data["preferences"]}
        return {"status": self.status}

    def _user_words(self):
        yield self.question
        if self.use_history and self.permissions.current():
            for exchange in reversed(self.memory.context.history[-2:]):
                yield exchange.question

    def _verify_tool_values(self, changes: dict, quotes: dict) -> bool:
        # 独立 build_chat_tools 只接收结构化参数，没有聊天原文；仍需本人预览确认。
        return not self._prepared or all(
            any(
                grounded_value(key, value, quotes.get(key, q), q) is not None
                for q in self._user_words()
            )
            for key, value in changes.items()
        )

    def propose_profile(self, args: ProfileUpdate) -> dict:
        if self._blocked:
            return {"status": self.status}
        self.explicit_write = True
        if ("profile", None) in self._receipts:
            return {"status": "skipped", "reason": "本轮不再单独提议保存资料"}
        changes = args.model_dump(exclude_none=True)
        if not changes or not self._verify_tool_values(changes, {}):
            return {"error": "请只使用当前对话中本人提供的资料值"}
        return self._save_changes("profile", changes)

    def update(self, args: PreferenceUpdate) -> dict:
        if self._blocked:
            return {"status": self.status}
        try:
            day = args.resolve(self.today)
        except (ValueError, OverflowError):
            return {"error": "请检查日期和结束时间，结束时间用 HH:MM"}
        self.explicit_write = True
        if any(kind == "preferences" for kind, _ in self._receipts):
            return {"status": "skipped", "reason": "本轮已处理过保存请求，请勿重复提交"}
        changes = args.model_dump(exclude={"scope", "value_evidence"}, exclude_none=True)
        if not changes or not self._verify_tool_values(changes, args.value_evidence):
            return {"error": "请逐字段引用本人原话中对应的时长或时刻"}
        return self._save_changes("preferences", changes, day)

    def _save_changes(self, kind: MemoryKind, proposed: dict, day: date | None = None) -> dict:
        """两类提议共用一次确认、版本核对和写入回执。"""
        profile = kind == "profile"
        self.tools.disable("propose_profile_update" if profile else "propose_preference_update")
        previous = self.memory.get_profile() if profile else self.memory.get_stored_preferences(day)
        changes, preview, unchanged = self._changes(previous, proposed)
        if not changes:
            return (
                self._record_write(kind, "unchanged", day) if unchanged else {"status": "skipped"}
            )

        scope = f"仅 {day}" if day else "长期"
        prompt = "将保存个人资料到本机" if profile else f"将保存到本机（{scope}）"
        if not self._approve(f"{kind}.write", f"{prompt} · {preview}"):
            status = "failed" if self.status == MemoryStatus.ERROR else "cancelled"
            return self._record_write(kind, status, day)

        try:
            with self.memory.confirmed_write(self.interaction_id, self._epoch, previous, changes):
                if profile:
                    self.memory.update_profile(**changes)
                else:
                    values = dict(changes)
                    if "study_end" in values:
                        values["study_end"] = time.fromisoformat(values["study_end"])
                    self.memory.set_preferences(only_on=day, **values)
        except StaleClaim:
            label = "资料" if profile else "偏好"
            self.notify(f"{label}或权限已变化，请重新核对后再保存。")
            return self._record_write(kind, "failed", day)

        if profile:
            self._profile.clear()
            self.notify("本机已保存个人资料。输入 /profile 可查看。")
        else:
            self._preferences.clear()
            self.notify(f"本机已保存学习偏好（{scope}）。")
        return self._record_write(kind, "saved", day, saved=changes)

    def _with_receipt(self, handler):
        def write(args):
            before = set(self._receipts)
            payload = handler(args)
            added = self._receipts.keys() - before
            if not added:
                return payload
            receipt = self._receipts[next(iter(added))]
            return ToolResult.local(
                receipt.text(), status=receipt.status, committed=receipt.status == "saved"
            )

        return write

    def _register_tools(self) -> None:
        self.tools.register(
            Tool(
                "search_memories",
                "跨会话查找已记录的事实、项目进展、经历、决定与原因，以及画像和偏好。用主题检索，仅返回当前有效摘要。",
                MemorySearch,
                self.search,
                reusable=True,
            )
        )
        self.tools.register(
            Tool(
                "skip_memory",
                "当用户要求本轮不记录或不再使用个人记忆时调用。",
                MemorySchema,
                self.skip_memory,
            )
        )
        self.tools.register(
            Tool(
                "propose_portrait_update",
                "记住或修订。value 概括现状与原因，更新沿用原 ref（可先查 search_memories），独立事项另存。协作 preference 的 value 仅填代码 code_first、explain_first、hands_on（本人动手）、provide、concise、detailed、example_first、hint_first。",
                PortraitUpdate if self.memory.scope.topic_id else GlobalPortraitUpdate,
                self._with_receipt(self.propose_portrait),
                changes_state=True,
            )
        )
        self.tools.register(
            Tool(
                "get_user_profile",
                "按字段查本人基本资料。",
                ProfileQuery,
                self.profile,
                reusable=True,
            )
        )
        self.tools.register(
            Tool(
                "propose_profile_update",
                "确认保存本人固定资料。动态目标用 propose_portrait_update。",
                ProfileUpdate,
                self._with_receipt(self.propose_profile),
                changes_state=True,
            )
        )
        self.tools.register(
            Tool(
                "get_study_preferences",
                f"查询长期或指定日期的专注时长、休息时长和学习结束时间。今天是 {self.today}。",
                PreferenceQuery,
                self.preferences,
                reusable=True,
                preview_batch=self._preview_preferences,
            )
        )
        self.tools.register(
            Tool(
                "propose_preference_update",
                "保存单日或长期计时偏好，只填变更项。本机确认后写入。",
                PreferenceUpdate,
                self._with_receipt(self.update),
                changes_state=True,
            )
        )


def build_chat_tools(
    memory: MemoryManager,
    *,
    today: date,
    confirm: Callable[[str], bool],
    notify: Callable[[str], None],
) -> ToolRegistry:
    """只使用工具时保留原入口，不提前读取记忆。"""
    return MemoryTurn(memory, today=today, confirm=confirm, notify=notify).tools
