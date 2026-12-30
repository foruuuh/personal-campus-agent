"""单轮事实记录。模型只接收工具公开内容，客户端领取独立回执。"""

from dataclasses import dataclass, field
from uuid import uuid4

from app.knowledge.store import EvidenceStore
from app.runtime.events import Presentation, Receipt, RunStatus
from app.tools.result import Execution


@dataclass(frozen=True, slots=True)
class Confirmation:
    action: str
    operation_id: str
    status: str


@dataclass(slots=True, repr=False)
class RunState:
    run_id: str = field(default_factory=lambda: uuid4().hex)
    status: RunStatus = RunStatus.RUNNING
    executions: list[Execution] = field(default_factory=list)
    evidence: EvidenceStore = field(default_factory=EvidenceStore)
    pending: dict[str, str] = field(default_factory=dict)
    confirmations: dict[str, Confirmation] = field(default_factory=dict)
    rounds: int = 0
    synthesizing: bool = False
    read_only: bool = False
    change_attempted: bool = False
    body: str | None = None
    presentation: Presentation | None = None
    # 失败退出时可指出哪些已规划的步骤没有执行，绝不在这里保存调用参数或凭据。
    scheduled: list[str] = field(default_factory=list)

    @property
    def receipts(self) -> tuple[Receipt, ...]:
        return tuple(
            Receipt(
                e.operation_id, e.name, e.result.status, e.result.local_reply, e.result.committed
            )
            for e in self.executions
            if e.result.local_reply and not e.cached
        )

    @property
    def operation_ids(self):
        return tuple(r.operation_id for r in self.receipts if r.committed)

    def render(self, body: str = "") -> str:
        return "\n\n".join(filter(None, (body.strip(), *(r.text for r in self.receipts))))

    def complete(self):
        if self.status != RunStatus.RUNNING:
            return
        if any(r.status == "unverified" for r in self.receipts):
            self.status = RunStatus.UNVERIFIED
        elif (
            self.pending
            or self.scheduled
            or any(r.status in ("failed", "unavailable", "error", "partial") for r in self.receipts)
        ):
            self.status = RunStatus.PARTIAL
        else:
            self.status = RunStatus.SUCCEEDED

    def fail(self, *, cancelled=False, unverified=False):
        if self.receipts:
            self.status = RunStatus.PARTIAL
        elif cancelled:
            self.status = RunStatus.CANCELLED
        elif unverified:
            self.status = RunStatus.UNVERIFIED
        else:
            self.status = RunStatus.FAILED

    @property
    def successful(self) -> bool:
        return self.status == RunStatus.SUCCEEDED
