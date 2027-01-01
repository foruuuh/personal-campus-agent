"""回答前的语义复核。审阅模型只能选择结论、原文及补查序号，不能指定任意工具、写入或授权。"""

import json
import logging
import re
from collections.abc import Callable
from datetime import date, datetime
from uuid import uuid4

from app.campus.szu.sports.evidence import venue_findings, venue_overview
from app.campus.szu.sports.tools import SportsEvidence
from app.core.budget import dialogue
from app.knowledge.evidence import (
    candidate_links,
    extractive_answer,
    has_only_guides,
)
from app.mcp.tools import PREFIX, external_names
from app.runtime.events import GuidePreview, Kind
from app.runtime.output import ApprovedBody, Revision
from app.runtime.presentation import DisplayOptions
from app.runtime.review.citations import notice_finding, verify_citations
from app.runtime.review.prompts import RETRY as _RETRY
from app.runtime.review.prompts import review_instruction
from app.runtime.review.protocol import Verdict
from app.tools.registry import ToolRegistry
from app.tools.result import Execution, Source, evidence_views

logger = logging.getLogger("campus.trace")

# 用户自己的记录，不需要校方依据。只查过这些时，回答默认直接输出。
PERSONAL_READS = frozenset(
    {
        "list_tasks",
        "task_history",
        "read_task_source",
        "search_memories",
        "get_user_profile",
        "get_study_preferences",
        "skip_memory",
    }
)
# 只决定要不要核验，不判定对错。误中时多一次核验，不会拦下回答。
_CHANGE_CLAIM = re.compile(
    r"(?:已|已经|刚刚?)(?:经)?(?:为你|帮你|给你|替你|把|将)?[^，。！？\n]{0,16}?"
    r"(?:预约|预订|订好|约好|取消|删除|删掉|添加|新增|加入|创建|保存|记下|记住|修改|更新|改为|改成|改到|标记|标为|提交|设置|开启|恢复)"
    r"|(?:预约|预订|取消|删除|添加|创建|保存|修改|更新|标记|提交|设置)(?:成功|好了|完成|完毕)"
)
_CAMPUS_FACT = re.compile(
    r"https?://|图书馆|教务|学院规定|学校规定|校历|公文|通知|场馆|球场|余量|空场|校巴|小巴|"
    r"选课|学分|学籍|奖学金|助学金|缴费|校园卡|研究生院|开放时间|办理"
)


def needs_evidence(text: str) -> bool:
    """没查过校方资料的回答，若提到变更结果或校方事实就仍要核验。"""
    return bool(_CHANGE_CLAIM.search(text) or _CAMPUS_FACT.search(text))


class AnswerReview:
    def __init__(
        self,
        tools: ToolRegistry,
        messages: list[dict],
        today,
        required: bool,
        *,
        follow_up: bool = False,
        now: datetime | None = None,
        evidence: Callable[[str], list[Execution]] | None = None,
        default_notice_position: Callable[[], int | None] | None = None,
    ):
        self.tools = tools
        self.messages = messages
        self.today = today
        self.now = now
        self.required = required
        self.follow_up = follow_up
        self.revising = False
        self.evidence = evidence
        self.default_notice_position = default_notice_position
        self.citations: tuple[Source, ...] | None = None
        self.guide_codes: tuple[str, ...] = ()

    def needed(self, text: str) -> bool:
        """按风险决定是否核验。校方事实和变更必须核验，用户自己的记录可以直接回答。"""
        run = self.tools.run
        if not run.executions:
            return self.required or self.revising
        # 被退回过的草稿必须再核对一次，不能改掉几个字就绕过。
        if self.revising or self.follow_up or run.change_attempted or run.receipts or run.pending:
            return True
        if any(e.name not in PERSONAL_READS for e in run.executions):
            return True
        return needs_evidence(text)

    def _unavailable(self, text: str, records: list[Execution]) -> Revision:
        """核验服务没有给出结论，不等于回答有错。保留草稿，说清哪些事没有发生。"""
        if observed := self.observed_answer():
            return Revision("", "", verified_alternative=observed)
        run = self.tools.run
        if any(isinstance(e.result.details, SportsEvidence) for e in run.executions):
            # 订单状态关系到付款和重复提交，只展示校方记录。
            return Revision("", self._booking_fallback(None))
        links = candidate_links(records)
        if run.change_attempted or run.receipts or run.pending or run.scheduled:
            return Revision("", "回答未能完成核验，请以本机操作记录为准。" + links)
        note = "以下回答未经核验，重要信息请以原文为准。"
        if self.tools.has_change_tools:
            note += "本轮没有执行预约、修改或删除。"
        return Revision("", f"{note}\n\n{text}{links}")

    def observed_answer(self) -> ApprovedBody | None:
        """不使用未经核验的草稿。仅当工具能独立证明本轮查询结果时提供备用正文。"""
        run = self.tools.run
        if run.change_attempted or run.receipts or run.pending or run.scheduled:
            return None
        if notice := notice_finding(run.executions):
            return notice
        facts = venue_findings(run.executions)
        if not facts:
            return None
        self.citations = ()
        self.guide_codes = ()
        run.presentation = DisplayOptions(run.executions).default()
        return ApprovedBody(facts)

    def _order_check(self, day: date | None) -> SportsEvidence | None:
        """只采用本轮目标日期的订单证据。参数校验失败和查错日期都不算核对过。"""
        for execution in reversed(self.tools.executions):
            evidence = execution.result.details
            if (
                execution.name == "list_sports_bookings"
                and isinstance(evidence, SportsEvidence)
                and (not day or not evidence.day or evidence.day == day)
            ):
                return evidence
        return None

    def _booking_fallback(self, day: date | None) -> str:
        for execution in reversed(self.tools.executions):
            evidence = execution.result.details
            if not isinstance(evidence, SportsEvidence):
                continue
            if evidence.day and day and evidence.day != day:
                continue
            return f"{evidence.summary}\n本轮未提交新的场馆操作。"
        if not self.tools.executions:
            return "本轮没有调用场馆工具，未查询订单，也未提交操作。"
        return _RETRY["booking"][1]

    def _lookup(self, response: Verdict, issue: str, guide_hint: str = "") -> dict | None:
        # 审阅模型只能建议读取，不接收它生成的工具名、写参数或授权。
        if issue == "missing_guide" or (
            (response.lookup_guide or guide_hint) and issue in {"incomplete", "conflict"}
        ):
            # 只有审阅模型判定缺少指南证据时才补查，沿用正常只读调度与权限检查。
            name = "search_campus_guides"
            query = (response.lookup_guide or guide_hint).strip()
            if not query:
                if any(e.name == name for e in self.tools.executions):
                    return None
                _, question = dialogue(self.messages)
                query = question[:200]
            args = {"query": query}
            previews = [
                e.result.preview
                for e in self.tools.executions
                if e.name == name and isinstance(e.result.preview, GuidePreview)
            ]
            available = {code for p in previews for code in p.codes}
            available.update(self.tools.evidence.previous_codes)
            within = [c for c in response.guide_pages if c in available]
            if guide_hint and not within and not response.lookup_guide:
                cited = {k.code for k in self.tools.evidence.cited}
                within = [c for c in self.tools.evidence.previous_codes if c in cited]
            if within:
                args["within"] = within
            elif not self.tools.evidence.pending and any(
                query == p.topic or query in p.aspects for p in previews
            ):
                return None
        elif issue == "missing_notice":
            position = response.lookup_position
            if not position and self.default_notice_position:
                position = self.default_notice_position()
            if not position:
                return None
            name, args = "get_notice_detail", {"position": position}
        elif issue == "booking" and response.lookup_booking_day:
            name = "list_sports_bookings"
            if self._order_check(response.lookup_booking_day):
                return None
            args = {"day": response.lookup_booking_day.isoformat()}
        elif (
            issue == "booking" and response.booking_request == "book" and not self.tools.executions
        ):
            # 未提取出日期时只取公开目录。不给订单查询猜日期，也不取全部个人订单。
            name, args = "query_sports_venues", {}
        elif issue in {"incomplete", "dates", "conflict"} and response.lookup_tasks:
            if any(
                e.name == "list_tasks" and e.result.status in {"ok", "empty"}
                for e in self.tools.executions
            ):
                return None
            name, args = "list_tasks", {"purpose": "read"}
        else:
            return None
        if not self.tools.is_available(name):
            return None
        return {
            "id": "review_" + uuid4().hex,
            "type": "function",
            "function": {"name": name, "arguments": json.dumps(args)},
        }

    def _notice_revision(self, response: Verdict) -> Revision:
        # 审阅指出缺证与本地发现引文错配，都可通过原执行器补读一次。
        self.tools.emit(Kind.REVIEW, status="missing_notice")
        return Revision(
            *_RETRY["missing_notice"],
            lookup=self._lookup(response, "missing_notice"),
            verified_alternative=notice_finding(self.tools.executions, notice_requested=True),
        )

    def __call__(self, text: str) -> Revision | ApprovedBody | None:
        issue = self._check(text)
        self.revising = isinstance(issue, Revision)
        return issue

    def _check(self, text: str) -> Revision | ApprovedBody | None:
        if not self.needed(text):
            self.tools.run.presentation = DisplayOptions(self.tools.executions).personal()
            return None
        from app.llm.client import review_answer

        self.tools.emit(Kind.REVIEW)
        self.citations = ()
        self.guide_codes = ()
        records = self.tools.evidence.visible(self.tools.executions)
        if self.evidence:
            records.extend(self.evidence(text))
        direct = not records
        history, question = dialogue(self.messages)
        payload = {
            "date": str(self.today),
            "history": history,
            "question": question,
            "results": [
                {
                    "ref": n,
                    "tool": e.name,
                    "status": e.result.status,
                    "committed": e.result.committed,
                    "data": e.result.content,
                    "citable": bool(e.result.source or e.result.notice_rows or e.result.references),
                }
                for n, e in enumerate(records, 1)
            ],
            "draft": text,
        }
        if self.now:
            payload["campus_time"] = self.now.isoformat(timespec="minutes")
        external = sorted(external_names(self.tools.names(keep="")))
        if external:
            payload["external_tools"] = external
        local = bool(self.tools.run.receipts)
        # 只有本轮实际执行的成功快照可生成界面，跨轮补证只用于引文核实。
        options = DisplayOptions(self.tools.executions)
        self.tools.run.presentation = options.default()
        if options.allowed:
            payload["display_options"] = options.allowed
        if overview := venue_overview(self.tools.executions):
            payload["venue_overview"] = overview
        if local:
            payload["local_receipts"] = local
        if local or options.allowed:
            payload["draft_lines"] = dict(enumerate(text.splitlines(), 1))
        logger.info("[Review] 核对回答依据 · %d 条工具记录", len(records))
        views = evidence_views(records)
        instruction = review_instruction(
            direct=direct,
            guides=any(e.name in {"search_campus_guides", "cached_campus_guides"} for e in records),
            notices=any(
                e.name in {"search_szu_notices", "get_notice_detail", "cached_notice_detail"}
                for e in records
            ),
            venues=bool(overview),
            external=bool(external) or any(e.name.startswith(PREFIX) for e in records),
            receipts=local,
            display=bool(options.allowed),
        )
        response = review_answer(
            json.dumps(payload, ensure_ascii=False),
            self.tools.permissions.current,
            instruction=instruction,
            **(
                {"on_evidence": self.tools.evidence.reviewed}
                if any(e.result.references for e in records)
                else {}
            ),
            **({"views": views} if views else {}),
            **(
                {"check_cancelled": self.tools.permissions.check_cancelled}
                if self.tools.on_event
                else {}
            ),
        )
        if response is None:
            return self._unavailable(text, records)
        logger.info("[Review] %s", response.verdict)
        records = self.tools.evidence.cite(records, response.citations)
        issue = response.verdict
        if issue == "missing_external":
            # 复核只标明遗漏，不接收它生成的工具调用或参数。
            return Revision(
                "上一稿遗漏了与用户委托匹配的外部能力。请按当前清单自主选择工具并依据实际返回作答。"
                if external
                else "",
                "本轮没有取得可核实的外部检索结果。",
            )
        if issue == "action" and local:
            # 拒绝本身就是终态。只认与回执绑定的确认记录，不能用另一项操作的拒绝消除核验。
            declined = {
                c.operation_id
                for c in self.tools.run.confirmations.values()
                if c.status == "declined" and c.operation_id
            }
            if all(not r.committed and r.operation_id in declined for r in self.tools.run.receipts):
                if not response.information_lines:
                    return ApprovedBody("")
                # 仍有独立的问答时只复核信息，不再开放写操作。
                return Revision(
                    "用户已取消操作，仅回答其余信息问题。",
                    "其余部分暂时无法核实。",
                    scope=frozenset(),
                )
        if issue == "ok" and response.operation is None and self.tools.has_change_tools:
            return self._unavailable(text, records)
        approved = None
        select_lines = (
            issue == "ok"
            and response.operation == "not_requested"
            and response.booking_request == "none"
            and not self.tools.run.change_attempted
            and options.allowed
            and response.information_lines
        )
        if issue in {"ok", "guide", "notice"} and (local or select_lines):
            if response.information_lines is not None:
                approved = ApprovedBody.select(text, response.information_lines)
            if approved is None and not local:
                return Revision(*_RETRY["incomplete"])
            if approved is None:
                return Revision(
                    "只回答独立的信息需求，省略已由本机展示的操作。", "其余部分暂时无法核实。"
                )
            if not approved.text:
                if local and issue == "ok":
                    return approved
                return Revision(*_RETRY["incomplete"])
            text = approved.text

        # 纯信息与变更判定矛盾时，重新核对依据，不给写工具下指令，也不直接放行草稿。
        if (
            response.operation == "not_requested"
            and response.booking_request == "none"
            and issue in {"action", "booking"}
        ):
            issue = "incomplete"
        # 余量不能证明是否已有本人订单。核验员已判定回答合理时，不据此推翻结论或要求发起预约。
        booking_tool = (
            "cancel_sports_booking" if response.booking_request == "cancel" else "book_sports_venue"
        )
        if (
            response.booking_request != "none"
            and issue not in {"ok", "guide", "notice"}
            and self.tools.is_available(booking_tool)
        ):
            checked = self._order_check(response.lookup_booking_day) or any(
                e.name in {"book_sports_venue", "cancel_sports_booking"}
                and isinstance(e.result.details, SportsEvidence)
                for e in self.tools.executions
            )
            if not checked and (
                response.lookup_booking_day or (direct and response.operation != "clarify")
            ):
                issue = "booking"
        if response.date_comparison and not response.date_comparison.consistent():
            issue = "dates"
        memory_results = {
            e.result.status
            for e in records
            if e.name
            in {"propose_profile_update", "propose_preference_update", "propose_portrait_update"}
        }
        if issue == "memory" and memory_results.intersection(
            {"saved", "unchanged", "cancelled", "failed"}
        ):
            # 不重放写操作。由 MemoryTurn 附上实际回执，只重写其余内容。
            return Revision(
                "保存结果由系统另行显示。去掉有关保存的说法，回答其余内容。",
                "收到。",
                scope=frozenset(),
            )
        if (
            issue not in {"memory", "booking"}
            and response.operation in {"preview", "completed"}
            and not local
            and not (
                issue == "ok" and response.operation == "completed" and "saved" in memory_results
            )
        ):
            issue = "action"
        if issue == "booking" and not self.tools.is_available(booking_tool):
            return Revision("", "当前会话无法发起场馆操作，未提交。")
        if issue == "missing_notice":
            return self._notice_revision(response)
        if issue in _RETRY:
            correction, fallback = _RETRY[issue]
            if issue == "action" and self.tools.is_available("reopen_task_draft"):
                correction += "本机存在未提交的待办预览。若用户委托恢复，实际调用 reopen_task_draft 才会出卡。"
            guide_hint = ""
            if (
                issue in {"conflict", "incomplete", "missing_guide"}
                and response.booking_request == "none"
                and not response.lookup_tasks
                and (passages := extractive_answer(records, response.citations))
            ):
                # 复核器能重读上一轮的来源，主模型却只看到历史回答。发生冲突时
                # 通过既有的只读工具将证据交回主模型，绝不把网页或模型文本拼进系统指令。
                if not self.tools.executions:
                    guide_hint = f"{passages.titles} {question}"[:200]
                fallback = passages.answer
            if issue == "booking" or (
                response.booking_request != "none" and issue in {"conflict", "incomplete", "action"}
            ):
                fallback = self._booking_fallback(response.lookup_booking_day)
            self.tools.emit(Kind.REVIEW, status=issue)
            scope = None
            if response.booking_request in {"book", "cancel"} and issue == "booking":
                # 查询照常可用。写操作只留用户委托的那一种，预约与取消不会因复核而互相放开。
                scope = self.tools.names(keep=booking_tool)
            lookup = self._lookup(response, issue, guide_hint)
            if local and issue in {"incomplete", "conflict"}:
                correction += "操作结果已单独显示，只重写其余信息部分。"
            if (
                issue == "conflict"
                and not lookup
                and has_only_guides(records)
                and self.tools.evidence.cited
            ):
                # 已核对到原文且无补查需求时，只修订事实。保留原调度器，避免再发起同一批查询。
                codes = sorted({key.code for key in self.tools.evidence.cited})
                self.tools.evidence.focus_revision()
                correction += "已核对的来源编号为 " + "、".join(codes) + "，请以这些原文为准重写。"
                scope = frozenset()
            # 复核只标记原稿中的片段。拒收生成的解释或指令，且不允许借此激活写工具。
            fragments = ()
            if issue == "conflict" and not local:
                fragments = tuple(
                    dict.fromkeys(q for q in response.unsupported if q.strip() and q in text)
                )
            verified = None
            if issue in {"incomplete", "conflict"} and not local:
                verified = notice_finding(self.tools.executions)
            if (
                issue in {"incomplete", "conflict"}
                and not local
                and not self.tools.run.change_attempted
                and not lookup
                and response.booking_request == "none"
                and not response.lookup_guide
                and not response.lookup_tasks
                and (facts := venue_findings(self.tools.executions))
            ):
                correction += (
                    "场馆结论以各项的 availability_status 和 note 为准，按实际查询范围回答。"
                )
                verified = ApprovedBody(facts)
            return Revision(correction, fallback, lookup, scope, fragments, verified)
        validated = verify_citations(self.tools, text, records, response)
        if isinstance(validated, Revision):
            if has_only_guides(records) and not local:
                return validated._replace(fallback=validated.fallback + candidate_links(records))
            return validated
        if validated == "missing_notice":
            return self._notice_revision(response)
        self.citations = validated.notices
        self.guide_codes = validated.guides
        self.tools.evidence.verify(self.guide_codes)
        if options.allowed:
            self.tools.run.presentation = options.resolve(response.presentation)
        return approved
