"""终端和桌面共用的对话流程。界面提供确认和通知方式。"""

from collections.abc import Callable
from datetime import date

from app.campus.szu.query import register_notice_tool
from app.campus.szu.schemas import DetailFetch
from app.campus.szu.shuttle import ShuttleService, ShuttleWatch, register_shuttle_tools
from app.campus.szu.sports.tools import register_booking_tools, register_sports_tool
from app.core.budget import dialogue
from app.knowledge.catalog import source_line
from app.knowledge.tools import guide_evidence, register_knowledge_tool
from app.mcp import EXTERNAL_GUIDE, MCPService, register_mcp_tools
from app.memory import Extraction, MemoryAgent, MemoryManager
from app.memory.agent import SemanticRequest
from app.memory.background import LearningJob, LearningSource
from app.memory.intent import skip_extraction
from app.memory.tools import MemoryTurn
from app.runtime.agent import CampusAgent
from app.runtime.context import ContextManager, campus_now
from app.runtime.output import OUTPUT_GUIDE, OutputPolicy
from app.runtime.presentation import with_overview
from app.runtime.review.checks import AnswerReview
from app.runtime.state import RunState
from app.tools.executor import MAX_CALLS_PER_ROUND
from app.tools.tasks import ReviewTasks, TaskTurn


def request_memory(instruction: str, question: str) -> Extraction:
    from app.llm.client import request_extraction

    return request_extraction(instruction, question)


def create_agent(
    memory: MemoryManager,
    *,
    confirm: Callable[[str], bool],
    notify: Callable[[str], None],
    auto_recall: bool = True,
    auto_extract: bool = True,
    extract: SemanticRequest = request_memory,
    on_delta: Callable[[str], None] | None = None,
    on_event: Callable | None = None,
    request_confirmation: Callable[[str, str], bool] | None = None,
    check_cancelled: Callable[[], None] | None = None,
    interaction_id: str | None = None,
    run: RunState | None = None,
    archive: bool = False,
    review_tasks: ReviewTasks | None = None,
    refresh_notices: Callable[[], str] | None = None,
    fetch_notice_detail: Callable[[str], DetailFetch] | None = None,
    sports_lookup: Callable | None = None,
    sports_bookings=None,
    review_booking: Callable | None = None,
    shuttle: ShuttleService | None = None,
    shuttle_watch: ShuttleWatch | None = None,
    mcp: MCPService | None = None,
) -> CampusAgent:
    memory_agent = MemoryAgent(extract) if auto_extract else None
    shuttle = shuttle or ShuttleService()

    def generate(messages):
        memory.pending_learning = None
        notices = []
        question = messages[-1]["content"]
        turn = MemoryTurn(
            memory,
            interaction_id=interaction_id,
            run=run,
            today=date.today(),
            confirm=confirm,
            notify=notices.append,
            check_cancelled=check_cancelled,
        )

        if auto_recall and memory.personal_mode and memory.long_term:
            from app.llm import client

            turn.selector = getattr(client, "select_memories", None)
        state = turn.tools.run
        turn.tools.on_event = on_event
        turn.permissions.request_confirmation = request_confirmation
        # 本机日期与待办和历史归档一致。校园服务按深圳时间运行，两次模型请求共享同一时刻。
        now = campus_now()
        context = ContextManager(turn, auto_recall=auto_recall, now=now)
        tasks = TaskTurn(turn, review_tasks) if memory.board else None
        notice_tools = register_notice_tool(turn, refresh_notices, fetch_notice_detail)
        if not memory.temporary:
            register_knowledge_tool(turn.tools, turn.working)
        if sports_lookup and memory.personal_mode and not memory.temporary:
            register_sports_tool(turn.tools, sports_lookup, turn.working)
            if sports_bookings:
                register_booking_tools(
                    turn.tools,
                    sports_bookings,
                    review_booking,
                    check_cancelled or (lambda: None),
                    turn.working,
                )
        register_shuttle_tools(turn.tools, shuttle, shuttle_watch, working=turn.working)
        external = bool(
            mcp and not memory.temporary and register_mcp_tools(turn.tools, mcp, check_cancelled)
        )
        prepared = context.prepare(messages)

        review = None

        def chat_reply():
            nonlocal review
            from app.llm.client import generate_reply

            prompt = context.compose(prepared, tasks)
            if memory.context.warning:
                notify(memory.context.warning)

            personal = memory.personal_mode and not memory.temporary

            def evidence(draft: str):
                extra = notice_tools.evidence() if personal and notice_tools else []
                if (
                    context.previous_guides
                    and turn.use_history
                    and turn.tools.is_available("search_campus_guides")
                    and turn.permissions.current()
                ):
                    extra.extend(
                        guide_evidence(
                            context.previous_guides,
                            draft,
                            turn.tools.evidence.visible(turn.tools.executions),
                            question=question,
                        )
                    )
                return extra

            # 只读请求同样可能声称查到了实时数据。写权限与核验需求相互独立。
            # 用户重问时不能让历史里的能力说明经闲聊通道直接复现。
            # 只决定是否核验，不推断意图，不替模型挑工具。
            history, current = dialogue(prompt)
            repeated = external and any(
                row["role"] == "user" and row["content"] == current for row in history
            )
            verify_context = (
                state.read_only
                or context.follows_query
                or bool(context.previous_guides)
                or repeated
            )
            review = AnswerReview(
                turn.tools,
                prompt,
                turn.today,
                required=verify_context or (personal and turn.tools.has_change_tools),
                follow_up=context.follows_query or bool(context.previous_guides),
                now=now,
                evidence=evidence,
                default_notice_position=notice_tools.default_position if notice_tools else None,
            )

            if not memory.temporary:
                prompt[0] = {
                    **prompt[0],
                    "content": prompt[0]["content"]
                    + OUTPUT_GUIDE
                    + (EXTERNAL_GUIDE if external else "")
                    + (
                        "\n用户再次提出了相同问题，请根据当前工具和资料重新判断。"
                        if repeated
                        else ""
                    )
                    + f"一次最多调用 {MAX_CALLS_PER_ROUND} 个工具，可以分批。",
                }
                turn.tools.output = OutputPolicy(
                    review=review,
                    allow_chat=not verify_context,
                    enrich=with_overview,
                    on_overflow=review.observed_answer,
                )

            if on_delta is None:
                return generate_reply(prompt, tools=turn.tools)

            def preview(delta: str):
                if check_cancelled:
                    check_cancelled()
                if not delta or turn.can_preview:
                    on_delta(delta)

            return generate_reply(prompt, tools=turn.tools, on_delta=preview)

        try:
            if check_cancelled:
                check_cancelled()
            answer = chat_reply()
            state.complete()
            if not state.successful:
                memory.allow_context = False
                return answer
            if check_cancelled:
                check_cancelled()
            body = state.body if state.body is not None else answer
            if notice_tools and body:
                body = notice_tools.render(
                    body,
                    review.citations if review else None,
                    cited_guide=bool(review and review.guide_codes),
                )
            footer = ""
            if review and review.guide_codes and body:
                footer = "\n\n" + source_line(review.guide_codes)
                turn.working.touched.add("guides")
            # 归档的来源尾注置于最后，下一轮可以重新查证。实时客户端单独排版本机回执。
            state.body = body + footer
            answer = context.finish(state.render(body) + footer, displayed=body)
            if check_cancelled:
                check_cancelled()
            if (
                memory_agent
                and memory.background
                and turn.can_learn
                and answer.strip()
                and not skip_extraction(answer)
            ):
                recent = tuple(
                    (t.question[:600], t.answer[:600])
                    for t in memory.context.history[-2:]
                    if not skip_extraction(t.question) and not skip_extraction(t.answer)
                )
                job = LearningJob(
                    LearningSource(turn.interaction_id, turn.epoch, memory.scope),
                    memory_agent,
                    turn.today,
                    question,
                    answer,
                    recent,
                    allow_related=memory.personal_mode and auto_recall,
                    selected_records=tuple(turn.record_refs)
                    if turn.record_refs
                    else turn.selected_records,
                )
                if archive:
                    memory.pending_learning = job
                else:
                    memory.background.submit(job)
            return answer
        finally:
            # 服务层统一呈现真实回执。其余本机提示不写入模型上下文。
            if turn.write_summary and state.receipts:
                notices.clear()
            for notice in notices:
                notify(notice)

    return CampusAgent(generate=generate, memory=memory, prepare_context=False)
