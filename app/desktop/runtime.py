"""桌面端每次只运行一轮。工作线程不操作窗口，也不会代替用户批准请求。"""

import logging
from datetime import date
from queue import Empty, Queue
from threading import get_ident
from time import monotonic
from uuid import uuid4

from openai import APIConnectionError, APIStatusError
from PySide6.QtCore import QThread, Signal
from sqlalchemy.exc import SQLAlchemyError

from app.campus.szu.schemas import DetailFetch
from app.campus.szu.shuttle import ShuttleService, ShuttleWatch
from app.conversation import create_agent
from app.core.budget import ContextOverflow
from app.db.history import ChatSummary, History
from app.memory import MemoryManager
from app.profile_commands import local_command
from app.task_tools import TaskReview
from app.tool_calling import AgentLoopError


def model_name() -> str | None:
    """未配置模型时仍可打开窗口和使用本机命令。"""
    try:
        from app.core.config import settings
    except (ValueError, OSError):
        return None
    if not settings.llm_api_key.get_secret_value().strip() or not settings.llm_base_url:
        return None
    return settings.llm_model.strip() or None


class _Trace(logging.Handler):
    def __init__(self, report):
        super().__init__(logging.INFO)
        self.report = report
        self.thread_id = get_ident()

    def emit(self, record):
        if record.thread == self.thread_id:
            self.report(record.getMessage().strip())


class TurnWorker(QThread):
    refresh_requested = Signal(object)
    detail_requested = Signal(str, object)
    task_review = Signal(object)
    approval = Signal(str)
    progress = Signal(str)
    delta = Signal(str)

    def __init__(
        self,
        memory: MemoryManager,
        question: str,
        *,
        recall: bool,
        extract: bool,
        history: History | None = None,
        chat_id: str | None = None,
        shuttle: ShuttleService | None = None,
        shuttle_watch: ShuttleWatch | None = None,
    ):
        super().__init__()
        self.memory = memory
        self.question = question
        self.recall = recall
        self.extract = extract
        self.local = question.startswith("/")
        self._choices = Queue()
        self.answer = ""
        self.failed = False
        self.notices = []
        self.trace = []
        self.history = history
        self.chat_id = chat_id
        self.shuttle = shuttle
        self.shuttle_watch = shuttle_watch
        self.interaction_id = uuid4().hex
        self.saved: ChatSummary | None = None
        self.save_failed = False

    def confirm(self, prompt: str) -> bool:
        if self.isInterruptionRequested():
            return False
        self.approval.emit(prompt)
        return self._choices.get() and not self.isInterruptionRequested()

    def review_tasks(self, review: TaskReview):
        self.check_cancelled()
        self.task_review.emit(review)
        selected = self._choices.get()
        self.check_cancelled()
        return selected or None

    def decide(self, approved):
        self._choices.put(approved)

    def stop(self):
        self.requestInterruption()
        self.decide(False)  # 关闭窗口时也能唤醒正在等用户确认的线程。

    def check_cancelled(self):
        if self.isInterruptionRequested():
            raise InterruptedError

    def refresh_notices(self):
        return self._board_request(self.refresh_requested) or "同步等待超时，以下为已有的本地结果。"

    def fetch_notice_detail(self, key: str) -> DetailFetch:
        # 首次连接可能需要先恢复登录，再请求正文。
        return self._board_request(self.detail_requested, key, timeout=85) or DetailFetch.TIMEOUT

    def _board_request(self, signal, *args, timeout=45):
        result = Queue()
        self.check_cancelled()
        signal.emit(*args, result)
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            self.check_cancelled()
            try:
                return result.get(timeout=0.2)
            except Empty:
                continue
        return None

    def report(self, text: str):
        self.trace.append(text)
        self.progress.emit(text)

    def run(self):
        log = logging.getLogger("campus.trace")
        level = log.level
        handler = _Trace(self.report)
        log.addHandler(handler)
        log.setLevel(logging.INFO)
        try:
            if self.local:
                self.report("[Local] 本机处理，不发送给模型")
                self.answer = local_command(
                    self.memory, self.question, today=date.today(), confirm=self.confirm
                )
            else:
                epoch = self.memory.context_epoch()
                agent = create_agent(
                    self.memory,
                    interaction_id=self.interaction_id,
                    confirm=self.confirm,
                    notify=self.notices.append,
                    auto_recall=self.recall,
                    auto_extract=self.extract,
                    on_delta=self.delta.emit,
                    archive=True,
                    check_cancelled=self.check_cancelled,
                    review_tasks=self.review_tasks,
                    refresh_notices=self.refresh_notices,
                    fetch_notice_detail=self.fetch_notice_detail,
                    shuttle=self.shuttle,
                    shuttle_watch=self.shuttle_watch,
                )
                self.answer = agent.chat(self.question)
                if self.history is not None and not self.memory.temporary:
                    try:
                        self.saved = self.memory.archive_turn(
                            self.history,
                            self.chat_id,
                            self.question,
                            self.answer,
                            interaction_id=self.interaction_id,
                            epoch=epoch,
                            notify=self.notices.append,
                        )
                        self.answer = self.saved.final_answer or self.answer
                    except (LookupError, SQLAlchemyError, ValueError):
                        # 生成已完成，保存失败不应丢掉用户可见的答案或重跑 Agent。
                        self.save_failed = True
                        if self.memory.portrait_only:
                            self.answer = "本机归档失败，画像未保存。"
                            self.memory.clear_short_term()
        except Exception as exc:  # noqa: BLE001 - 仅显示已知错误，原始异常可能包含密钥或原话。
            self.failed = True
            if isinstance(exc, InterruptedError):
                self.answer = "已停止生成，本轮没有加入对话历史。"
            elif isinstance(exc, ContextOverflow):
                self.answer = str(exc)
            elif isinstance(exc, AgentLoopError):
                self.answer = "未能获得完整回复，本轮没有加入对话历史。请重试。"
            elif isinstance(exc, APIStatusError):
                self.answer = f"模型服务返回 HTTP {exc.status_code}，请检查配置或稍后重试。"
            elif isinstance(exc, APIConnectionError):
                self.answer = "暂时无法连接模型，请检查网络后重试。"
            elif isinstance(exc, SQLAlchemyError):
                self.answer = "本机数据库操作失败，请核对个人记忆。"
            elif self.local and isinstance(exc, ValueError):
                self.answer = "命令参数有误，请用 /help 查看示例。"
            else:
                self.answer = "这次请求没有完成。请检查模型配置或稍后重试。"
        finally:
            self.memory.pending_learning = None
            log.removeHandler(handler)
            log.setLevel(level)
            handler.close()
