"""终端和桌面共用的对话流程。界面提供确认和通知方式。"""

from collections.abc import Callable
from datetime import date

from app.agent import CampusAgent
from app.memory import Extraction, MemoryAgent, MemoryManager, portrait
from app.memory.agent import SemanticRequest
from app.memory.tools import MemoryTurn
from app.task_tools import TaskTurn, quick_list, task_list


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
) -> CampusAgent:
    memory_agent = MemoryAgent(extract) if auto_extract else None

    def generate(messages):
        memory.pending_learning = None
        notices = []
        question = messages[-1]["content"]
        pending, memory.pending_choice = memory.pending_choice, None
        period = quick_list(question) if memory.board else None
        if period:
            # 已确认清单可直接在本机回答，连提取请求也不用发出。
            memory.allow_context = False
            return task_list(memory.board, date.today(), period)
        turn = MemoryTurn(
            memory,
            interaction_id=interaction_id,
            today=date.today(),
            confirm=confirm,
            notify=notices.append,
            memory_agent=memory_agent,
        )
        tasks = TaskTurn(turn, question) if memory.board else None
        if tasks and pending and (reply := tasks.resolve_choice(pending)):
            return reply
        context = turn.prepare_messages(
            messages, auto_recall=auto_recall, auto_extract=auto_extract
        )
        if tasks and turn.tools.is_available("list_tasks"):
            context = [
                {**context[0], "content": context[0]["content"] + tasks.instruction()},
                *context[1:],
            ]

        def chat_reply():
            # 纯记忆轮次可以在本机完成，不必加载聊天客户端。
            from app.llm.client import generate_reply

            current = portrait.personalize(turn, context) if auto_recall else context
            prepared = memory.compose(current, turn.tools.schemas(), include=turn.use_history)
            if memory.context.warning:
                notify(memory.context.warning)
            if on_delta is None:
                return generate_reply(prepared, tools=turn.tools)

            def preview(delta: str):
                # 运行中工具也可能改变授权状态。最终内容始终取 respond 的返回值。
                if check_cancelled:
                    check_cancelled()
                if turn.can_preview or not delta:
                    on_delta(delta)

            return generate_reply(prepared, tools=turn.tools, on_delta=preview)

        try:
            if check_cancelled:
                check_cancelled()
            if turn.tools.local_reply is not None:
                return turn.tools.local_reply
            answer = turn.respond(chat_reply)
            if check_cancelled:
                check_cancelled()
            if tasks:
                tasks.remember_options(answer)
            if tasks and tasks.receipt:
                answer = tasks.receipt + ("\n" + turn.write_summary if turn.write_summary else "")
            if turn.write_summary:
                notices.clear()
            batch = portrait.observations(turn, question)
            if check_cancelled:
                check_cancelled()
            if archive:
                memory.pending_learning = batch
            else:
                portrait.commit(memory.portrait, batch, notify)
            return answer
        except Exception:
            if tasks and tasks.receipt:
                notify(tasks.receipt)
            raise
        finally:
            # 如果保存之后聊天失败，仍要让用户看到已经提交的回执。
            for notice in notices:
                notify(notice)

    return CampusAgent(generate=generate, memory=memory, prepare_context=False)
