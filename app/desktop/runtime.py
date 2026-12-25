"""Qt 线程适配器。业务和确认等待由 ChatRun 管理。"""

from PySide6.QtCore import QThread, Signal

from app.services import ChatRun, Kind
from app.services.diagnostics import trace_line


class TurnWorker(QThread):
    event = Signal(object)
    trace_added = Signal(str)

    def __init__(self, job: ChatRun):
        super().__init__()
        self.job = job
        self.trace = []
        self.notices = []
        self.result = None

    def stop(self):
        self.requestInterruption()
        self.job.cancel()

    def deliver(self, event):
        if line := trace_line(event):
            self.trace.append(line)
            self.trace_added.emit(line)
        if event.kind == Kind.NOTICE:
            self.notices.append(event.text)
        self.event.emit(event)

    def run(self):
        self.result = self.job.run(self.deliver)
