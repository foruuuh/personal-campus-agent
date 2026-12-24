"""终端和桌面共用的对话流程。界面提供确认和通知方式。"""

from collections.abc import Callable
from datetime import date

from app.agent import CampusAgent
from app.campus.szu.query import register_notice_tool
from app.campus.szu.schemas import DetailFetch
from app.campus.szu.shuttle import ShuttleService, ShuttleWatch, register_shuttle_tools
from app.context_manager import ContextManager
from app.memory import Extraction, MemoryAgent, MemoryManager, portrait
from app.memory.agent import SemanticRequest
from app.memory.tools import MemoryTurn
from app.task_tools import ReviewTasks, TaskTurn, quick_list, task_list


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
    check_cancelled: Callable[[], None] | None = None,
    interaction_id: str | None = None,
    archive: bool = False,
    review_tasks: ReviewTasks | None = None,
    refresh_notices: Callable[[], str] | None = None,
    fetch_notice_detail: Callable[[str], DetailFetch] | None = None,
    shuttle: ShuttleService | None = None,
    shuttle_watch: ShuttleWatch | None = None,
) -> CampusAgent:
    memory_agent = MemoryAgent(extract) if auto_extract else None
    shuttle = shuttle or ShuttleService()

    def generate(messages):
        memory.pending_learning = None
        memory.portrait_only = False
        notices = []
        question = messages[-1]["content"]
        turn = MemoryTurn(
            memory,
            interaction_id=interaction_id,
            today=date.today(),
            confirm=confirm,
            notify=notices.append,
            memory_agent=memory_agent,
            check_cancelled=check_cancelled,
        )

        context = ContextManager(turn, auto_recall=auto_recall, auto_extract=auto_extract)
        period = quick_list(question) if memory.board else None
        if period:
            if memory.pending_choice:
                memory.pending_action = None
            # 明确查看清单仍可离线完成，与模型查询使用相同的筛选和引用。
            turn.use_local_data()
            return context.finish(task_list(memory.board, turn.today, period, working=turn.working))
        tasks = TaskTurn(turn, question, review_tasks) if memory.board else None
        notice_tools = register_notice_tool(turn, refresh_notices, fetch_notice_detail)
        register_shuttle_tools(turn.tools, shuttle, shuttle_watch)
        if tasks and memory.pending_choice and (reply := tasks.resolve_choice()):
            return context.finish(reply)
        prepared = context.prepare(messages)

        def chat_reply():
            from app.llm.client import generate_reply

            prompt = context.compose(prepared, tasks)
            if memory.context.warning:
                notify(memory.context.warning)
            if on_delta is None:
                return generate_reply(prompt, tools=turn.tools)

            def preview(delta: str):
                # 运行中工具也可能改变授权状态。最终内容始终取 respond 的返回值。
                if check_cancelled:
                    check_cancelled()
                if turn.can_preview or not delta:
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
                answer = notice_tools.render(answer)
            if tasks and tasks.receipt:
                answer = tasks.receipt + ("\n" + turn.write_summary if turn.write_summary else "")
            if turn.write_summary:
                notices.clear()
            batch = portrait.observations(turn, question)
            if check_cancelled:
                check_cancelled()
            if archive:
                memory.pending_learning = batch
                memory.portrait_only = turn.portrait_only
                if turn.portrait_only:
                    answer = "已识别画像，等待本机归档。" if batch else "本轮没有新增或更改画像。"
            else:
                changes = portrait.commit(memory.portrait, batch, notify)
                if turn.portrait_only:
                    answer = portrait.receipt(batch, changes)
            return context.finish(answer)
        except Exception:
            if tasks and tasks.receipt:
                notify(tasks.receipt)
            raise
        finally:
            # 如果保存之后聊天失败，仍要让用户看到已经提交的回执。
            for notice in notices:
                notify(notice)

    return CampusAgent(generate=generate, memory=memory, prepare_context=False)
