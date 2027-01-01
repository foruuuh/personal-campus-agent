"""单轮执行与事件收发。可由命令行同步驱动，或由任意客户端在工作线程中驱动。"""

from collections.abc import Callable
from dataclasses import replace
from datetime import date
from threading import Condition
from threading import Event as StopFlag
from uuid import uuid4

from openai import APIConnectionError, APIStatusError
from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu.sports.reservations import Decision as BookingDecision
from app.core.budget import ContextOverflow
from app.knowledge.evidence import candidate_links
from app.llm.transport import ModelTimeout
from app.runtime.conversation import create_agent
from app.runtime.events import Event, Kind, Result, RunStatus
from app.runtime.state import Confirmation, RunState
from app.services.commands import local_command
from app.services.access import collect_access
from app.services.contracts import PausedTasks, TaskDraft
from app.tools.executor import AgentLoopError


def model_name() -> str | None:
    try:
        from app.core.config import settings
    except (ValueError, OSError):
        return None
    if not settings.llm_api_key.get_secret_value().strip() or not settings.llm_base_url:
        return None
    return settings.llm_model.strip() or None


def failure_message(exc, local):
    if isinstance(exc, InterruptedError):
        return "已停止生成，本轮没有加入对话历史。"
    if isinstance(exc, ContextOverflow):
        return str(exc)
    if isinstance(exc, ModelTimeout):
        return "模型响应超时，已停止等待。本轮未生成完整回答。"
    if isinstance(exc, AgentLoopError):
        return "未能获得完整回复，本轮没有加入对话历史。请重试。"
    if isinstance(exc, APIStatusError):
        return f"模型服务返回 HTTP {exc.status_code}，请检查配置或稍后重试。"
    if isinstance(exc, APIConnectionError):
        return "暂时无法连接模型，请检查网络后重试。"
    if isinstance(exc, SQLAlchemyError):
        return "本机数据库操作失败，请核对个人记忆。"
    if local and isinstance(exc, ValueError):
        return "命令参数有误，请用 /help 查看示例。"
    return "这次请求没有完成。请检查模型配置或稍后重试。"


class ChatRun:
    """每次执行独立编号。确认仅响应当前请求一次，取消可唤醒等待的工作线程。"""

    def __init__(
        self,
        session,
        question,
        *,
        recall=True,
        extract=True,
        archive=True,
        stream=True,
        task_cards=True,
        live_services=True,
        allow_mcp=None,
        read_only=False,
    ):
        self._session = session
        self._app = session._app
        self._question = question
        self.local = question.startswith("/")
        self.state = RunState(read_only=read_only)
        self.id = self.state.run_id
        self._recall = recall
        self._extract = extract and not read_only
        self._archive = archive and not session.temporary
        self._stream = stream
        self._task_cards = task_cards
        self._live_services = live_services
        # 保留离线客户端的默认行为，终端可单独允许外部工具。
        self._allow_mcp = live_services if allow_mcp is None else allow_mcp
        self._cancelled = StopFlag()
        self._lock = Condition()
        self._waiting = None
        self._answer = None
        self._sequence = 0
        self._started = False
        self._sink = None
        self._active_tool = {}

    def cancel(self):
        with self._lock:
            self._cancelled.set()
            self._lock.notify_all()

    def _check(self):
        if self._cancelled.is_set():
            raise InterruptedError

    def respond(self, request_id, answer) -> bool:
        with self._lock:
            if not self._waiting or self._waiting[0] != request_id or self._cancelled.is_set():
                return False
            if self._waiting[1] == "booking":
                if answer is not None and not isinstance(answer, BookingDecision):
                    return False
            elif self._waiting[1] == "tasks":
                if (
                    answer is not None
                    and not isinstance(answer, PausedTasks)
                    and not (
                        isinstance(answer, tuple) and all(isinstance(d, TaskDraft) for d in answer)
                    )
                ):
                    return False
            elif type(answer) is not bool:
                return False
            self._answer = answer
            self._waiting = None
            self._lock.notify_all()
            return True

    def _send(self, kind, **data):
        if kind == Kind.TOOL_STARTED:
            self._active_tool = {
                k: data[k] for k in ("tool", "call_id", "operation_id") if k in data
            }
        elif kind == Kind.TOOL_FINISHED:
            self._active_tool = {}
        self._sequence += 1
        self._sink(Event(self.id, self._sequence, kind, **data))

    def _ask(self, text="", *, review=None, booking=None, action="local.clear"):
        request_id = uuid4().hex
        with self._lock:
            self._check()
            self._waiting = (
                request_id,
                "booking" if booking else "tasks" if review is not None else "simple",
            )
        self.state.pending[request_id] = action
        self._send(
            Kind.CONFIRM,
            request_id=request_id,
            action=action,
            text=text,
            review=review,
            booking=booking,
            **self._active_tool,
        )
        with self._lock:
            self._lock.wait_for(lambda: self._waiting is None or self._cancelled.is_set())
            cancelled = self._cancelled.is_set()
            self._waiting = None
            result, self._answer = self._answer, None
        accepted = bool(result) and not isinstance(result, PausedTasks)
        self.state.pending.pop(request_id, None)
        status = "cancelled" if cancelled else "approved" if accepted else "declined"
        self.state.confirmations[request_id] = Confirmation(
            action, self._active_tool.get("operation_id", ""), status
        )
        self._send(
            Kind.RESOLVED,
            request_id=request_id,
            action=action,
            **self._active_tool,
            status=status,
        )
        self._check()
        return result

    def _delta(self, text):
        self._check()
        self._send(Kind.DELTA if text else Kind.RESET, text=text)

    def _notify(self, text):
        self._send(Kind.NOTICE, text=text)

    def _execute(self):
        self._check()
        memory = self._session._memory
        if self.local:
            answer = local_command(memory, self._question, today=date.today(), confirm=self._ask)
            return Result(answer, local=True)

        epoch = memory.context_epoch()
        features = self._live_services and not memory.temporary
        agent = create_agent(
            memory,
            interaction_id=self.id,
            run=self.state,
            confirm=self._ask,
            notify=self._notify,
            request_confirmation=lambda action, text: self._ask(text, action=action),
            auto_recall=self._recall,
            auto_extract=self._extract,
            on_delta=self._delta if self._stream else None,
            on_event=self._send,
            archive=self._archive,
            check_cancelled=self._check,
            review_tasks=(lambda tasks: self._ask(review=tasks, action="tasks.add"))
            if self._task_cards
            else None,
            refresh_notices=(lambda: self._app.notices.refresh(self._check)) if features else None,
            fetch_notice_detail=(lambda key: self._app.notices.fetch_detail(key, self._check))
            if features
            else None,
            sports_bookings=self._app.sports.bookings
            if features and memory.personal_mode
            else None,
            review_booking=(
                lambda card: self._ask(
                    booking=card, action="sports.cancel" if card.cancel else "sports.book"
                )
            )
            if self._task_cards
            else None,
            sports_lookup=(lambda query: self._app.sports.lookup(query, self._check))
            if features and memory.personal_mode
            else None,
            shuttle=self._app.shuttle.routes,
            shuttle_watch=self._app.shuttle.watch if features else None,
            mcp=self._app.mcp if self._allow_mcp and not memory.temporary else None,
        )
        answer = agent.chat(self._question)
        self.state.complete()
        if not self.state.successful or not self._archive:
            return Result(answer, failed=not self.state.successful)
        try:
            saved = memory.archive_turn(
                self._app._history,
                self._session._chat_id,
                self._question,
                answer,
                interaction_id=self.id,
                operation_ids=self.state.operation_ids,
                epoch=epoch,
                notify=self._notify,
            )
            self._session._chat_id = saved.id
            return Result(saved.final_answer or answer, saved=saved)
        except (LookupError, SQLAlchemyError, ValueError):
            # 已产生真实回答，归档失败不能重放有副作用的工具。
            return Result(answer, save_failed=True)

    def run(self, sink: Callable[[Event], None]) -> Result:
        with self._lock:
            if self._started:
                raise RuntimeError("本轮已经执行过。")
            self._started = True
            self._sink = sink
        try:
            self._send(Kind.STARTED, status="local" if self.local else "chat")
            with self._app._active_turn(self._session, self) as error:
                if error:
                    result = Result(error, self.local, failed=True)
                    self.state.fail()
                else:
                    try:
                        with collect_access() as access:
                            result = self._execute()
                        self.state.complete()
                    except Exception as exc:
                        self.state.fail(cancelled=isinstance(exc, InterruptedError))
                        error = failure_message(exc, self.local)
                        if self.state.receipts:
                            error = "其余步骤未完成。以下是本机已收到的结果，请勿重复提交。"
                        if isinstance(exc, (ModelTimeout, APIConnectionError)):
                            error += candidate_links(
                                self.state.evidence.visible(self.state.executions)
                            )
                        self.state.body = error
                        result = Result(self.state.render(error), self.local, failed=True)
                    finally:
                        self._session._memory.pending_learning = None
                    if access and not self.state.read_only and not self._cancelled.is_set():
                        result = replace(
                            result,
                            access=tuple(access),
                            resume_query=not (
                                self.state.change_attempted
                                or self.state.receipts
                                or self.state.confirmations
                                or result.failed
                            ),
                        )
            result = replace(
                result,
                status=self.state.status,
                receipts=self.state.receipts,
                body=self.state.body,
                presentation=self.state.presentation if not result.failed else None,
            )
            if self.state.status == RunStatus.CANCELLED:
                kind = Kind.CANCELLED
            elif result.failed:
                kind = Kind.PARTIAL if result.receipts else Kind.FAILED
            else:
                kind = Kind.COMPLETED
            self._send(kind, result=result, status=self.state.status)
            return result
        finally:
            self._sink = None
            with self._lock:
                self._waiting = None
