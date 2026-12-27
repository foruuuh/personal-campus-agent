"""终端和桌面共用的对话流程。界面提供确认和通知方式。"""

from collections.abc import Callable
from datetime import date

from app.agent import CampusAgent
from app.answer_review import AnswerReview
from app.campus.szu.query import register_notice_tool
from app.campus.szu.schemas import DetailFetch
from app.campus.szu.shuttle import ShuttleService, ShuttleWatch, register_shuttle_tools
from app.campus.szu.sports.tools import register_booking_tools, register_sports_tool
from app.context_manager import ContextManager
from app.knowledge.catalog import source_line
from app.knowledge.tools import guide_evidence, register_knowledge_tool
from app.memory import Extraction, MemoryAgent, MemoryManager
from app.memory.agent import SemanticRequest
from app.memory.background import LearningJob, LearningSource
from app.memory.intent import skip_extraction
from app.memory.tools import MemoryTurn
from app.task_tools import ReviewTasks, TaskTurn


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
    archive: bool = False,
    review_tasks: ReviewTasks | None = None,
    refresh_notices: Callable[[], str] | None = None,
    fetch_notice_detail: Callable[[str], DetailFetch] | None = None,
    sports_lookup: Callable | None = None,
    sports_bookings=None,
    review_booking: Callable | None = None,
    shuttle: ShuttleService | None = None,
    shuttle_watch: ShuttleWatch | None = None,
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
            today=date.today(),
            confirm=confirm,
            notify=notices.append,
            check_cancelled=check_cancelled,
        )

        turn.tools.on_event = on_event
        turn.permissions.request_confirmation = request_confirmation
        context = ContextManager(turn, auto_recall=auto_recall)
        tasks = TaskTurn(turn, question, review_tasks) if memory.board else None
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
        if tasks and memory.pending_choice and (reply := tasks.resolve_choice()):
            return context.finish(reply)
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
                        guide_evidence(context.previous_guides, draft, turn.tools.executions)
                    )
                return extra

            review = AnswerReview(
                turn.tools,
                prompt,
                turn.today,
                required=(personal and turn.tools.has_change_tools)
                or bool(context.previous_guides),
                evidence=evidence,
                default_notice_position=notice_tools.default_position if notice_tools else None,
            )

            def needs_review():
                # 逐次确认模式下，公开指南也需核对出处。不打开个人数据权限。
                return review.enabled and (
                    personal or bool(context.previous_guides) or "guides" in turn.working.touched
                )

            turn.tools.check_draft = lambda text: review(text) if needs_review() else None
            turn.tools.hold_preview = needs_review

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
            if turn.tools.local_reply is not None:
                return context.finish(turn.tools.local_reply)
            answer = turn.respond(chat_reply)
            if check_cancelled:
                check_cancelled()
            if tasks:
                tasks.remember_options(answer)
            if notice_tools and turn.tools.local_reply is None:
                answer = notice_tools.render(answer, review.citations if review else None)
            if review and review.guide_codes and turn.tools.local_reply is None:
                answer += "\n\n" + source_line(review.guide_codes)
                turn.working.touched.add("guides")
            if turn.tools.receipt:
                answer = turn.tools.receipt + (
                    "\n" + turn.write_summary if turn.write_summary else ""
                )
            if turn.write_summary:
                notices.clear()
            answer = context.finish(answer)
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
                )
                if archive:
                    memory.pending_learning = job
                else:
                    memory.background.submit(job)
            return answer
        except Exception:
            if turn.tools.receipt:
                notify(turn.tools.receipt)
            raise
        finally:
            # 如果保存之后聊天失败，仍要让用户看到已经提交的回执。
            for notice in notices:
                notify(notice)

    return CampusAgent(generate=generate, memory=memory, prepare_context=False)
