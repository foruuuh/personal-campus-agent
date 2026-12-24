"""一次提问使用一套工具。用户身份、日期和确认入口都由本机提供。"""

import json
import logging
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import date, time
from uuid import uuid4

from pydantic import Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError

from app.db.claims import StaleClaim
from app.db.models import EDUCATION_LABELS
from app.memory import MemoryManager
from app.memory.agent import MemoryAgent, SemanticRequest
from app.memory.dates import parse_day
from app.memory.decisions import resolve_decision
from app.memory.extractor import (
    explicit_save,
    extract_source,
    only_memory_statement,
    supports_preferences,
    supports_profile,
    temporary_scope,
)
from app.memory.intent import MemoryIntent, isolate_history, plan_intent
from app.memory.recall import (
    MemoryStatus,
    RecallPlan,
    direct_profile_fields,
    inject_context,
    is_profile_lookup,
    plan_recall,
)
from app.memory.receipts import MemoryResult, WriteReceipt, WriteStatus, disputes_save
from app.memory.schemas import (
    PREFERENCES,
    PROFILE_FIELDS,
    FieldDecision,
    HistoryScope,
    HistoryTopic,
    MemoryAction,
    MemoryDraft,
    MemoryField,
    MemoryKind,
    MemorySchema,
    PreferenceField,
    ProfileField,
    ProfileMemory,
    RequestKind,
    StudyPreferences,
)
from app.permissions import PermissionManager
from app.tool_calling import AgentLoopError, UnknownToolError, build_registry
from app.tool_registry import Tool, ToolRegistry
from app.working_memory import WorkingMemory

logger = logging.getLogger("campus.trace")

LABELS = {
    "name": "称呼",
    "university": "学校",
    "college": "学院",
    "major": "专业",
    "education_level": "学历阶段",
    "grade": "年级",
    "research_direction": "研究方向",
    "study_end": "最晚结束时间",
    "focus_minutes": "专注分钟数",
    "break_minutes": "休息分钟数",
}


class ProfileQuery(MemorySchema):
    fields: list[ProfileField] = Field(min_length=1, max_length=len(PROFILE_FIELDS))


class ProfileUpdate(ProfileMemory):
    pass


class PreferenceScope(MemorySchema):
    scope: str = Field(
        description="必填，长期、今天、明天或 YYYY-MM-DD",
        pattern=r"^(长期|今天|明天|[0-9]{4}-[0-9]{2}-[0-9]{2})$",
    )

    def resolve(self, today: date) -> date | None:
        if self.scope == "长期":
            return None
        return parse_day(self.scope, today)


class PreferenceQuery(PreferenceScope):
    fields: list[PreferenceField] = Field(min_length=1, max_length=len(PREFERENCES))


class PreferenceUpdate(StudyPreferences, PreferenceScope):
    pass


def _preview(values: dict) -> str:
    # 引号和转义让昵称中的换行等字符无法伪造确认提示。
    if values.get("education_level") is not None:
        values = {**values, "education_level": EDUCATION_LABELS[values["education_level"]]}
    return "、".join(
        f"{LABELS[key]} {json.dumps(value, ensure_ascii=False) if value is not None else '未设置'}"
        for key, value in values.items()
    )


# 仅供单日工具、纯本地模式和旧接口使用。新协议中漏掉的字段不得补写。
_EXPLICIT = FieldDecision(missing="ADD", different="UPDATE")
_SKIP = FieldDecision(missing="IGNORE", different="IGNORE")


class MemoryTurn:
    """一次提问共享授权和已查询字段。下一次提问重新创建，不跨轮复用。"""

    def __init__(
        self,
        memory: MemoryManager,
        *,
        today: date,
        confirm: Callable[[str], bool],
        notify: Callable[[str], None],
        memory_agent: MemoryAgent | None = None,
        semantic_request: SemanticRequest | None = None,
        interaction_id: str | None = None,
        check_cancelled: Callable[[], None] | None = None,
    ):
        self.memory = memory
        # 独立创建工具时也先同步会话版本，再捕获查询引用和授权范围。
        self._epoch = memory.sync_context()
        self.working = WorkingMemory(
            memory.focus, memory.related, topics=memory.topics.model_copy(deep=True)
        )
        self.interaction_id = interaction_id or uuid4().hex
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
        if memory_agent is not None and semantic_request is not None:
            raise ValueError("memory_agent 和 semantic_request 只需提供一个")
        # 旧调用方也走同一条提取路径。没有传模型时，保留独立使用的本地模式。
        self._memory_agent = (
            MemoryAgent(semantic_request, require_decisions=False)
            if semantic_request is not None
            else memory_agent
        )
        self._agent_active = False
        self._prepared = False
        self.portrait = None
        self.needs_evidence = True
        self.request_kind: RequestKind = "contextual"
        self.history_scope: HistoryScope = "conversation"
        self.history_topics: tuple[HistoryTopic, ...] = ()
        self.history_terms: tuple[str, ...] = ()
        self._isolate_history = False
        self.portrait_only = False
        self.auto_recall = False
        self.question = ""
        self._no_portrait = False
        self.tools = build_registry(self.permissions)
        self._register_tools()
        self.status: MemoryStatus | None = None  # 尚未查询
        self._profile_lookup: tuple[str, ...] = ()
        self._receipts: dict[str, WriteReceipt] = {}
        self._skipped_after_denial: str = ""
        self._statement_only = False
        self._memory_only = False
        self._draft = MemoryDraft()
        self._plans: dict[MemoryField, FieldDecision] | None = None
        self._actions: dict[MemoryField, MemoryAction] = {}
        self._intent = MemoryIntent("none")
        self._source: str | None = None
        self._profile_allowed = True
        self._preference_allowed = True
        self._profile: dict = {}
        self._preferences: dict[date | None, dict] = {}
        if memory.temporary:
            self.status = MemoryStatus.DECLINED
            self.tools.restrict_to()

    @property
    def memory_actions(self) -> dict[MemoryField, MemoryAction]:
        """本轮实际选中的长期记忆提议，不代表用户已授权或写入成功。"""
        return self._actions.copy()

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
            and not self._no_portrait
            and not self._profile_lookup
            and (not self._statement_only or self.portrait_only)
            and self._intent.kind not in ("material", "blocked")
        )

    def recall_exclusions(self):
        return (
            set(self._profile)
            | set(self._draft.profile)
            | set(self._draft.preferences)
            | set(self._actions)
            | {k for group in self._preferences.values() for k in group}
        )

    def decline_portrait(self):
        self._no_portrait = True
        self.memory.allow_context = False
        self._decline()

    def _decline(self) -> None:
        self.status = MemoryStatus.DECLINED
        if not self._profile_lookup:
            self.tools.restrict_to()
            logger.info("[Memory] DECLINED · 本轮不再使用记忆")
            return

        # 只按提问中的字段选择措辞，绝不拼接资料值或推断是否保存过。
        if self._profile_lookup == ("name",):
            reply = "你这次没有授权我查看姓名，所以我无法确认你叫什么。"
        else:
            reply = "你这次没有授权我查看个人资料，所以我无法确认这些信息。"
        self.tools.finish_locally(reply)
        logger.info("[Memory] DECLINED · 未授权，本地直接回答")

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

    def _read(self, plan: RecallPlan, *, automatic: bool = False) -> dict:
        """自动检索和模型主动查询都经过这里，只为新增的字段请求授权。"""
        if self._blocked:
            return {}
        fields = (*plan.profile, *plan.preferences)

        def allowed() -> bool:
            if self.memory.can_request_sharing(fields, plan.day, self._epoch):
                return True
            self._decline()
            restriction = "本机共享权限限制了本次查询。请在「个人记忆」中核对。"
            if self._profile_lookup:
                self.tools.finish_locally(restriction)
            else:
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
            preview.append(f"个人资料 · {_preview(ask_profile)}")
        if any(value is not None for value in ask_prefs.values()):
            preview.append(f"学习偏好（{plan.day or '长期'}） · {_preview(ask_prefs)}")
        if core.intersection(fields):
            self.tools.hide_details()
        if preview:
            if not self._approve("memory.read", "将向模型发送" + "；".join(preview)):
                return {}
            # 确认弹窗等待期间，其他窗口可能已更正、遗忘或收紧权限。
            if not allowed():
                return {}
            self.tools.hide_details()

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
        if automatic:
            logger.info("[Memory] 自动检索命中 %d 项 · %s", count, self.status.name)
        return result

    def _review_only(self, fields: dict[MemoryField, int | str]) -> None:
        """明确忽略的字段不用查库。仅为避免重复追问，在本机比对不确定的候选。"""
        if not self._plans:
            return
        current = {}
        for key, value in fields.items():
            plan = self._plans[key]
            action: MemoryAction = "IGNORE"
            if "ASK" in (plan.missing, plan.different):
                kind = "profile" if key in PROFILE_FIELDS else "preferences"
                if kind not in current:
                    try:
                        current[kind] = (
                            self.memory.get_profile()
                            if kind == "profile"
                            else self.memory.get_stored_preferences(None)
                        )
                    except SQLAlchemyError:
                        logger.info("[Memory Decision] 本机比对失败，跳过追问")
                        continue
                action = resolve_decision(
                    key, value, getattr(current[kind], key, None), plan
                ).action
            self._actions[key] = action
            logger.info("[Memory Decision] %s · %s", action, key)

    def _prepare_writes(self, question: str, *, auto_extract: bool, auto_recall: bool) -> None:
        """只处理注入资料前的用户原话。工具可见性与实际执行分别检查。"""
        self._isolate_history = isolate_history(question)
        if self._isolate_history:
            self.memory.allow_context = False
        if auto_extract and self._memory_agent is not None:
            self._agent_active = True

            def need_scene():
                text = "".join(question.split()).rstrip("！!。")
                return bool(
                    text
                    and text not in {"你好", "您好", "谢谢", "好的", "确认", "取消", "继续"}
                    and not is_profile_lookup(text)
                    and (
                        (self.memory.personal_mode and self.working.topics.turns)
                        or (
                            auto_recall
                            and self.memory.portrait
                            and self.memory.portrait.has_active(self.memory.scope.topic_id)
                        )
                    )
                )

            result = self._memory_agent.analyze(question, need_scene=need_scene)
            if self.memory.personal_mode:
                self.needs_evidence = result.needs_evidence
                self.request_kind = result.request_kind
                self.history_scope = result.history_scope
                self.history_topics = result.history_topics
                self.history_terms = result.history_terms
            self.portrait = result.portrait
            intent, self._draft = result.intent, result.draft
            self._plans = result.decisions
            self.portrait_only = bool(
                result.intent.kind == "facts"
                and self.portrait
                and not self._draft.profile
                and not self._draft.preferences
                and self.portrait.signals
                and any(
                    s.subject == "self" and s.basis in ("explicit", "correction")
                    for s in self.portrait.signals
                )
            )
            self._memory_only = result.memory_only or self.portrait_only
            self._review_only(result.review_only)
        else:
            intent = plan_intent(question)
            if auto_extract and intent.source:
                self._draft = extract_source(intent.source)
        self._intent = intent
        self._source = intent.source
        explicit = explicit_save(self._source)
        logger.info("[Memory] 本轮意图 · %s", intent.kind)
        if self._draft.profile or self._draft.preferences or self._actions:
            self.tools.hide_details()
            self._statement_only = intent.kind == "facts" and (
                self._plans is not None or only_memory_statement(question, source=intent.source)
            )
            if self._statement_only:
                # 新值已由本人给出。旧值只在本地预览，无需先向模型共享。
                self.tools.disable("get_user_profile", "get_study_preferences")
        if self._agent_active:
            self._profile_allowed = bool(self._draft.profile)
            # 自动长期记忆由 Memory Agent 提议。只向聊天模型保留显式单日设置。
            self._preference_allowed = (
                not self._memory_only and explicit and temporary_scope(self._source)
            )
        else:
            self._profile_allowed = explicit or (auto_extract and bool(self._draft.profile))
            self._preference_allowed = explicit
        if not self._profile_allowed or self._memory_only or self._defer_writes:
            self.tools.disable("propose_profile_update")
        elif self._agent_active:
            # 不再向模型主动提议写入。已有的候选仍须经过草稿冲突核对和本人确认。
            self.tools.omit_from_prompt("propose_profile_update")
        if not self._preference_allowed:
            self.tools.disable("propose_preference_update")

    @property
    def _defer_writes(self) -> bool:
        # 混合任务先生成正文，再由本机统一预览。单日明确设置仍由日期工具处理。
        return (
            self._agent_active
            and self._intent.kind == "mixed"
            and not temporary_scope(self._intent.source)
        )

    def prepare_messages(
        self, messages: list[dict], *, auto_recall: bool = True, auto_extract: bool = True
    ) -> list[dict]:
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
                instruction = "\n当前是临时对话。只能参考这段对话，不能访问或保存个人记忆。"
                return [
                    {**messages[0], "content": messages[0]["content"] + instruction},
                    *messages[1:],
                ]
            return messages
        self._prepare_writes(question, auto_extract=auto_extract, auto_recall=auto_recall)
        if self._intent.kind == "material":
            self.tools.restrict_to(status="skipped")
            return messages
        if self._statement_only or self.portrait_only:
            return messages
        if self._plans and self._intent.kind == "mixed" and messages[0]["role"] == "system":
            # 只传固定职责说明，不把旧资料、提取 JSON 或未经确认的提议发给聊天模型。
            system = messages[0]
            messages = [
                {
                    **system,
                    "content": system["content"]
                    + "\n本轮包含独立任务和记忆事项。只输出独立任务的答案。"
                    "本机会另行处理全部记忆事项。正文省略资料变更、能力说明、保存建议、"
                    "确认和记忆澄清。用户明确给出的条件可直接用于本轮任务。",
                },
                *messages[1:],
            ]
        plan = plan_recall(question, self.today)
        self._profile_lookup = direct_profile_fields(question, plan)
        # 用户这次已经给出的新值优先，不要再请求共享相应的旧值。
        if self._draft.profile or self._draft.preferences or self._actions:
            plan = replace(
                plan,
                profile=tuple(
                    k
                    for k in plan.profile
                    if k not in self._draft.profile and k not in self._actions
                ),
                preferences=tuple(
                    k
                    for k in plan.preferences
                    if k not in self._draft.preferences and k not in self._actions
                ),
            )
        if not plan.blocked and (not auto_recall or not (plan.profile or plan.preferences)):
            return messages
        if plan.blocked:
            self._decline()
        data = self._read(plan, automatic=True)
        if self.status is MemoryStatus.DECLINED:
            # 只保留当前问题，模型仍可直接回答其中独立的部分。
            system = messages[0]
            return [
                {
                    **system,
                    "content": system["content"]
                    + "本轮未授权使用记忆，不要再查询、写入或推测个人资料。"
                    "只能说明未获授权，不能声称用户未提供或未保存资料。继续处理其余可独立完成的请求。",
                },
                messages[-1],
            ]
        if self._profile_lookup:
            # 已注入所需字段，聊天不再需要工具。本机按字段核查仍经 _read 授权。
            lookups = ("get_user_profile", "get_study_preferences")
            self.tools.restrict_to(*lookups, status="skipped")
            self.tools.omit_from_prompt(*lookups)
            logger.info("[Memory] 仅核对个人资料，模型无需工具")
        return inject_context(messages, data)

    def _record_write(
        self,
        kind: MemoryKind,
        status: WriteStatus,
        day: date | None = None,
        *,
        saved: dict | None = None,
    ) -> dict:
        """模型工具和本地补充写入共用回执，同一类别本轮只处理一次。"""
        label = "个人资料" if kind == "profile" else "长期学习偏好"
        if day is not None:
            label = f"{day} 的学习偏好"
        fields = tuple(LABELS[key] for key in saved) if saved else ()
        self._receipts[kind] = WriteReceipt(label, status, fields)
        if status == "cancelled":
            # 拒绝后不再询问另一类，即使模型已经把两类都提取出来。
            if self._draft.preferences and "preferences" not in self._receipts:
                self._skipped_after_denial = "本轮学习偏好未更新。"
            if self._draft.profile and "profile" not in self._receipts:
                self._skipped_after_denial = "本轮个人资料未更新。"
        return {"status": status}

    @property
    def result(self) -> MemoryResult:
        return MemoryResult(
            receipts=tuple(self._receipts.values()),
            skipped=self._skipped_after_denial,
            pending=()
            if self._blocked
            else tuple(LABELS[k] for k, action in self._actions.items() if action == "ASK"),
        )

    @property
    def write_summary(self) -> str:
        return self.result.write_summary

    @property
    def can_preview(self) -> bool:
        """资料核对、变更和授权相关回复需要先校正身份或合并本机回执。"""
        # 临时对话从一开始就禁用个人记忆，DECLINED 在这里不代表有回执待核对。
        if self.memory.temporary:
            return True
        return not (
            self._profile_lookup
            or self.status is not None
            or self._draft.profile
            or self._draft.preferences
            or self._actions
            or self._receipts
            or self._statement_only
        )

    def respond(self, generate: Callable[[], str]) -> str:
        """纯记忆直接生成本机回执。独立任务先成功生成，再统一确认并组装答案。"""
        if self._memory_only:
            logger.info("[Memory] 纯记忆请求 · 由本机直接回复")
            self.offer_updates()
            return self.finalize_reply("收到。")
        try:
            answer = generate()
        except UnknownToolError:
            if not self._receipts:
                raise
            message = "模型请求了未注册的工具，本轮剩余操作已停止。"
            if self._draft.preferences and "preferences" not in self._receipts:
                message += "本轮学习偏好未更新。"
            if self._draft.profile and "profile" not in self._receipts:
                message += "本轮个人资料未更新。"
            return self.write_summary + message
        if self.tools.local_reply is not None:
            # 任务已由本机提交或拒绝。不要在结束本轮后再次弹出记忆提议。
            return self.tools.local_reply
        if (
            self._plans is None
            and disputes_save(answer)
            and (self._draft.profile or self._draft.preferences or self._actions)
        ):
            # 聊天正文不能授权保存。若指出内容是素材或明确否决，停止尚未提交的提议。
            logger.info("[Memory] 正文与候选用途冲突，停止补充保存")
            self._draft = MemoryDraft()
            self._actions = {k: v for k, v in self._actions.items() if v != "ASK"}
            self._profile_allowed = self._preference_allowed = False
        else:
            self.offer_updates()
        return self.finalize_reply(answer)

    def finalize_reply(self, answer: str) -> str:
        """待本轮保存完成，再组装用户看到且进入短期记忆的唯一回答。"""
        if not self._receipts and self._profile_lookup and self.status is MemoryStatus.FOUND:
            for prefix, field in (
                ("我叫", "name"),
                ("我是", "name"),
                ("我的名字是", "name"),
                ("我就读于", "university"),
                ("我的专业是", "major"),
                ("我的研究方向是", "research_direction"),
            ):
                value = self._profile.get(field)
                if value and re.match(
                    rf"{prefix}\s*(?:\*\*)?{re.escape(value)}(?:\*\*)?(?:[，,。！？、\s]|$)",
                    answer,
                ):
                    answer = "你" + answer[1:]
                    break
        return self.result.reply(answer, statement_only=self._statement_only)

    def _changes(self, current, proposed: dict, *, daily: bool = False) -> tuple[dict, str, bool]:
        """本地选择分支。只有 ADD 和 UPDATE 的内容可以进入授权预览。"""
        changes, preview = {}, []
        unchanged = True
        for key, value in proposed.items():
            plan = _EXPLICIT if daily or self._plans is None else self._plans.get(key, _SKIP)
            decision = resolve_decision(key, value, getattr(current, key, None), plan)
            if not daily:
                self._actions[key] = decision.action
                logger.info("[Memory Decision] %s · %s", decision.action, key)
            unchanged = unchanged and decision.unchanged
            if decision.action not in ("ADD", "UPDATE"):
                continue
            changes[key] = value
            item = _preview({key: value})
            if decision.previous is not None:
                previous = _preview({key: decision.previous}).removeprefix(LABELS[key] + " ")
                item += f"（原值 {previous}）"
            preview.append(item)
        return changes, "、".join(preview), unchanged

    def offer_updates(self) -> None:
        """模型成功生成回复后调用一次。补充工具未处理的类别，复用同一套校验和确认。"""
        if self._blocked:
            return
        draft = self._draft
        profile = draft.profile if "profile" not in self._receipts else {}
        preferences = draft.preferences if "preferences" not in self._receipts else {}
        if not (profile or preferences):
            return
        logger.info(
            "[Memory] 自动提取候选 · 资料 %d 项，长期偏好 %d 项", len(profile), len(preferences)
        )
        kind = "profile"
        try:
            if profile:
                self.propose_profile(ProfileUpdate.model_validate(profile), automatic=True)
            if preferences and not self._blocked:
                kind = "preferences"
                self.update(PreferenceUpdate(scope="长期", **preferences), automatic=True)
        except ValidationError:
            self._record_write(kind, "failed")
            self.notify("自动提取的字段格式或范围有误，已跳过本次提议。")
        except SQLAlchemyError:
            self._record_write(kind, "failed")
            self.status = MemoryStatus.ERROR
            self.notify("本次记忆更新失败，请用 /profile 或 /prefs 核对已保存的设置。")
        finally:
            self._draft = MemoryDraft()  # 校验完成后再清空，本轮不再补提。

    def profile(self, args: ProfileQuery) -> dict:
        if self._intent.kind == "material":
            return {"status": "skipped", "reason": "本轮仅处理材料"}
        if self._statement_only and not self._blocked:
            return {"status": "skipped", "reason": "本轮仅更新记忆，不查询旧值"}
        data = self._read(RecallPlan(profile=tuple(args.fields)))
        if self.status is MemoryStatus.FOUND:
            return {"status": self.status, **data["profile"]}
        return {"status": self.status}

    def _preview_preferences(self, queries):
        if (
            self._blocked
            or self._statement_only
            or not self.memory.long_term
            or self._intent.kind in ("blocked", "material")
        ):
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
                lines.append(f"学习偏好（{day or '长期'}） · {_preview(visible)}")
        if lines and not self._approve("memory.read", "将向模型发送" + "；".join(lines)):
            return
        if self.permissions.current():
            self.tools.hide_details()
            for day, data in pending.items():
                self._preferences.setdefault(day, {}).update(data)

    def preferences(self, args: PreferenceQuery) -> dict:
        if self._intent.kind == "material":
            return {"status": "skipped", "reason": "本轮仅处理材料"}
        if self._blocked:
            return {"status": self.status}
        if self._statement_only:
            return {"status": "skipped", "reason": "本轮仅更新记忆，不查询旧值"}
        try:
            day = args.resolve(self.today)
        except (ValueError, OverflowError):
            return {"error": "范围请用长期、今天、明天或 YYYY-MM-DD"}
        data = self._read(RecallPlan(preferences=tuple(args.fields), day=day))
        if self.status is MemoryStatus.FOUND:
            return {"status": self.status, **data["preferences"]}
        return {"status": self.status}

    def _verified_changes(self, kind: MemoryKind, changes: dict) -> dict:
        """只使用草稿中的值。额外字段丢弃，同一字段有不同值则整类暂停。"""
        fields = getattr(self._draft, kind)
        common = fields.keys() & changes.keys()
        if any(fields[k] != changes[k] for k in common):
            self._draft = replace(self._draft, **{kind: {}})
            logger.info("[Memory] 工具提议与语义候选冲突，本轮跳过该类别")
            return {}
        if changes.keys() - fields.keys():
            logger.info("[Memory] 已忽略未经核验的附加字段")
        return dict(fields) if common else {}

    def propose_profile(self, args: ProfileUpdate, *, automatic: bool = False) -> dict:
        if self._blocked:
            return {"status": self.status}
        if not self._profile_allowed:
            return {"status": "skipped", "reason": "本轮不提议保存个人资料"}
        if "profile" in self._receipts:
            return {"status": "skipped", "reason": "本轮已处理过资料保存请求"}
        changes = args.model_dump(exclude_none=True)
        if not changes:
            return {"error": "请至少提供一项明确的个人资料"}

        if self._agent_active:
            if not automatic and (self._memory_only or self._defer_writes):
                return {"status": "skipped", "reason": "本轮记忆由本机统一核对"}
            changes = self._verified_changes("profile", changes)
            if not changes:
                return {"status": "skipped", "reason": "与核验过的资料不符"}
        if (
            self._plans is None
            and self._source is not None
            and not supports_profile(self._source, changes)
        ):
            return {"status": "skipped", "reason": "请只使用本轮本人明确提供的字段"}
        if self._statement_only and changes.keys() - self._draft.profile.keys():
            return {"status": "skipped", "reason": "不能将原话里的值用于其他资料字段"}
        if self._draft.profile:
            # 用户亲口给出的更正优先，防止模型从“从 A 改为 B”里选回 A。
            changes = ProfileUpdate.model_validate({**changes, **self._draft.profile}).model_dump(
                exclude_none=True
            )
        self.tools.disable("propose_profile_update")
        previous = self.memory.get_profile()
        changes, preview, unchanged = self._changes(previous, changes)
        if not changes:
            if not unchanged:
                return {"status": "skipped"}
            logger.info("[Memory] 个人资料无变化，跳过保存")
            return self._record_write("profile", "unchanged")
        if not self._approve("profile.write", f"将保存个人资料到本机 · {preview}"):
            return self._record_write(
                "profile", "failed" if self.status == MemoryStatus.ERROR else "cancelled"
            )
        try:
            with self.memory.confirmed_write(self.interaction_id, self._epoch, previous, changes):
                self.memory.update_profile(**changes)
        except StaleClaim:
            self.notify("资料或权限已变化，请重新核对后再保存。")
            return self._record_write("profile", "failed")
        self._profile.clear()
        self.notify("本机已保存个人资料。输入 /profile 可查看。")
        return self._record_write("profile", "saved", saved=changes)

    def update(self, args: PreferenceUpdate, *, automatic: bool = False) -> dict:
        if self._blocked:
            return {"status": self.status}
        if not automatic and not self._preference_allowed:
            return {"status": "skipped", "reason": "本轮未明确要求保存偏好"}
        if "preferences" in self._receipts:
            return {"status": "skipped", "reason": "本轮已处理过保存请求，请勿重复提交"}
        changes = args.model_dump(exclude={"scope"}, exclude_none=True)
        if not changes:
            return {"error": "请至少提供一项明确的偏好"}
        try:
            day = args.resolve(self.today)
        except (ValueError, OverflowError):
            return {"error": "请检查日期和结束时间，结束时间用 HH:MM"}

        if self._agent_active and day is None:
            if not automatic:
                return {"status": "skipped", "reason": "长期偏好由本机统一预览"}
            changes = self._verified_changes("preferences", changes)
            if not changes:
                return {"status": "skipped", "reason": "与核验过的偏好不符"}
        elif self._source is not None and not supports_preferences(
            self._source, changes, day, self.today
        ):
            return {"status": "skipped", "reason": "偏好数值或日期范围与本轮原话不符"}
        if day is None and self._draft.preferences:
            changes = {**changes, **self._draft.preferences}
        self.tools.disable("propose_preference_update")
        previous = self.memory.get_stored_preferences(day)
        changes, preview, unchanged = self._changes(previous, changes, daily=day is not None)
        if not changes:
            if not unchanged:
                return {"status": "skipped"}
            logger.info("[Memory] 学习偏好无变化，跳过保存")
            return self._record_write("preferences", "unchanged", day)
        label = f"仅 {day}" if day else "长期"
        if not self._approve("preferences.write", f"将保存到本机（{label}） · {preview}"):
            return self._record_write(
                "preferences", "failed" if self.status == MemoryStatus.ERROR else "cancelled", day
            )

        try:
            with self.memory.confirmed_write(self.interaction_id, self._epoch, previous, changes):
                self.memory.set_preferences(
                    only_on=day,
                    study_end=time.fromisoformat(changes["study_end"])
                    if "study_end" in changes
                    else None,
                    focus_minutes=changes.get("focus_minutes"),
                    break_minutes=changes.get("break_minutes"),
                )
        except StaleClaim:
            self.notify("偏好或权限已变化，请重新核对后再保存。")
            return self._record_write("preferences", "failed", day)
        self._preferences.clear()
        self.notify(f"本机已保存学习偏好（{label}）。")
        return self._record_write("preferences", "saved", day, saved=changes)

    def _register_tools(self) -> None:
        self.tools.register(
            Tool(
                "get_user_profile",
                "仅核对身份资料中与本次问题直接相关、尚未提供的字段。此工具不含兴趣、习惯、经历或协作偏好，不能用身份资料推断这些内容。",
                ProfileQuery,
                self.profile,
                reusable=True,
            )
        )
        self.tools.register(
            Tool(
                "propose_profile_update",
                "用户明确介绍本人或要求更新资料时，合并本轮明确提供的字段，一次提议保存。"
                "只提及研究生时填 graduate，不能推断学院、硕博或年级。由本机询问用户确认。"
                "不能删除或保存他人信息。只返回状态。",
                ProfileUpdate,
                self.propose_profile,
            )
        )
        self.tools.register(
            Tool(
                "get_study_preferences",
                f"仅查询学习计时数据（专注分钟、休息分钟、最晚结束时间）。今天是 {self.today}。讲解顺序和其他协作偏好由上下文提供。",
                PreferenceQuery,
                self.preferences,
                reusable=True,
                preview_batch=self._preview_preferences,
            )
        )
        self.tools.register(
            Tool(
                "propose_preference_update",
                "用户明确要求保存本人的学习偏好时调用，需本机确认。只填要改的字段，结束时间用 HH:MM。"
                "范围不清先追问。不能删除、保存他人习惯或代替用户确认。",
                PreferenceUpdate,
                self.update,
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
