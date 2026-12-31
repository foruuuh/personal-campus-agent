"""每个桌面工作区一个提醒时钟。只展示横幅，不抢输入焦点或替用户操作。"""

from concurrent.futures import ThreadPoolExecutor

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication

from app.desktop.reminders import ReminderPanel
from app.desktop.widgets import ACCENT, button
from app.services import StorageError


def summary(items):
    counts = [sum(r.kind == kind for r in items) for kind in ("soon", "today", "overdue")]
    return " · ".join(
        f"{count} 项{label}"
        for count, label in zip(counts, ("即将到期", "今天到期", "已逾期"))
        if count
    )


class TaskAlerts:
    def __init__(self, window):
        self.window = window
        self.service = window.service.reminders
        self.banner = button(
            "bell",
            "待办提醒",
            "查看并整理待办提醒",
            lambda: self.open(window),
            role="noticeAlert",
            color=ACCENT,
            size=16,
        )
        self.banner.hide()
        self.timeout = QTimer(window, singleShot=True, interval=60_000)
        self.timeout.timeout.connect(self.banner.hide)
        self.timer = QTimer(window, singleShot=True)
        self.timer.timeout.connect(self.tick)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="task-alerts")
        self.future = None
        self.recheck = False
        self.shown = set()
        self.dialog = None
        self.closed = False

    def current(self):
        return (
            not self.closed
            and not self.window.closing
            and self.service is self.window.service.reminders
            and not self.window.service.auth.changing
        )

    def refresh(self):
        if self.current():
            self.recheck = self.future is not None
            self.timer.start(100)

    def _poll(self, collected=()):
        options = self.service.options()
        if not options.enabled:
            return (), (), False
        fresh = collected + self.service.poll()
        return fresh, self.service.list_pending(), options.desktop_alerts

    def tick(self):
        if self.closed or self.window.closing:
            return
        if not self.current() or self.window.worker or QApplication.activeModalWidget():
            self.recheck = self.future is not None
            self.timer.start(2000)
            return
        if not self.future:
            self.future = self.pool.submit(self._poll)
        if not self.future.done():
            self.timer.start(100)
            return
        future, self.future = self.future, None
        self.timer.start(30_000)
        try:
            fresh, pending, native = future.result()
        except StorageError:
            return
        if self.recheck:
            # 对话、编辑窗口或设置可能已改变待办。保留领取过的提醒，重新核对当前状态。
            self.recheck = False
            self.future = self.pool.submit(self._poll, fresh)
            self.timer.start(100)
            return
        self.window.task_badge.setText(str(len(pending)))
        self.window.task_badge.setVisible(bool(pending) and self.window.tasks_btn.isEnabled())
        active = {(item.task.id, item.task.version, item.kind) for item in pending}
        if not self.shown.issubset(active):
            self.banner.hide()
            self.shown.clear()
        fresh = [r for r in fresh if (r.task.id, r.task.version, r.kind) in active]
        if not fresh:
            return
        self.shown = {(r.task.id, r.task.version, r.kind) for r in fresh}
        counts = summary(fresh)
        text = counts
        if len(fresh) == 1 and self.window.page.session.scope.main:
            task = fresh[0].task
            title = self.banner.fontMetrics().elidedText(
                task.data.title, Qt.TextElideMode.ElideRight, 220
            )
            when = task.data.due[11:]
            text = "  ·  ".join(filter(None, (title, when, counts.removeprefix("1 项"))))
        action = "保留、改期还是删除？" if any(r.kind == "overdue" for r in fresh) else "查看待办"
        self.banner.setText(f"  {text.replace('&', '&&')}    {action}  →")
        self.banner.setAccessibleName(f"{text}，{action}")
        self.banner.show()
        if self.window.isActiveWindow():
            self.timeout.start()
        if native:
            self.window.native_alert("待办提醒", counts, lambda: self.open(self.window))

    def open(self, parent):
        if not self.current() or self.window.worker or self.dialog:
            return
        if parent is self.window and QApplication.activeModalWidget():
            return
        self.banner.hide()
        self.recheck = self.future is not None
        self.timer.stop()
        if self.window.isMinimized():
            self.window.showNormal()
        if parent is self.window:
            parent.raise_()
            parent.activateWindow()
        self.dialog = ReminderPanel(parent, self.service, self.service.board)
        self.dialog.exec()
        self.dialog.deleteLater()
        self.dialog = None
        if self.current():
            self.window.refresh()
            self.timer.start(100)

    def close(self):
        self.closed = True
        self.timer.stop()
        self.timeout.stop()
        self.banner.hide()
        if self.dialog:
            self.dialog.reject()
        self.pool.shutdown(wait=False, cancel_futures=True)
