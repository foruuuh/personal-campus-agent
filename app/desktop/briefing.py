"""应用内每日投递和只读简报窗口，共用当前工作区的一个后台队列。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from time import monotonic

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from app.desktop.briefing_panel import BriefingPanel, BriefingSettings
from app.desktop.portrait_panel import PortraitPanel
from app.desktop.widgets import ACCENT, button
from app.services import StorageError


class BriefingController:
    def __init__(self, window):
        self.window = window
        self.service = window.service.briefing
        self.banner = button(
            "sun-horizon",
            "每日简报",
            "打开每日简报",
            self.open,
            role="noticeAlert",
            color=ACCENT,
            size=17,
        )
        self.banner.hide()
        self.timeout = QTimer(window, singleShot=True, interval=90_000)
        self.timeout.timeout.connect(self.dismiss)
        self.timer = QTimer(window, singleShot=True)
        self.timer.timeout.connect(self.tick)
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="daily-briefing")
        self.epoch = 0
        self.closed = False
        self.job = self.dialog = self.shown = None
        self.wait_since = None

    def current(self):
        return (
            not self.closed
            and self.service is self.window.service.briefing
            and not self.window.service.auth.changing
        )

    def start(self):
        self.epoch += 1
        self.job = None
        self.dismiss()
        if not self.closed:
            self.timer.start(1500)

    def close(self):
        self.closed = True
        self.timer.stop()
        self.dismiss()
        if self.dialog:
            self.dialog.reject()
        self.pool.shutdown(wait=False, cancel_futures=True)

    def dismiss(self):
        self.timeout.stop()
        self.banner.hide()
        self.shown = None
        self.banner.setText("每日简报")
        self.banner.setAccessibleName("每日简报")

    def submit(self, automatic):
        epoch = self.epoch
        self.job = self.pool.submit(
            self.service.build,
            automatic=automatic,
            online=not self.window.local,
            active=lambda: self.current() and self.epoch == epoch,
        )
        self.timer.start(100)

    def tick(self):
        if self.closed:
            return
        if not self.current():
            self.timer.start(2000)
            return
        if self.shown and self.shown.day != date.today():
            self.dismiss()
        if self.dialog is None:
            if self.window.worker or QApplication.activeModalWidget():
                # 可能正在修改资料。稍后重新取数，已生成的建议由服务按输入复用。
                self.job = None
                self.timer.start(2000)
                return
            if not self.job:
                # 给已在进行的同步一次收尾机会，不唤起登录或额外发起同步。
                if self.window.notices.busy:
                    self.wait_since = self.wait_since or monotonic()
                    if monotonic() - self.wait_since < 20:
                        self.timer.start(2000)
                        return
                self.wait_since = None
                self.submit(True)
                return
        if not self.job:
            return
        if not self.job.done():
            self.timer.start(100)
            return
        job, self.job = self.job, None
        if not self.dialog:
            self.timer.start(30_000)
        try:
            digest = job.result()
            if digest is None:
                if self.dialog:
                    self.submit(False)
                return
            if self.dialog:
                self.dialog.display(digest)
                # 到点后本人已经看到，无需关窗再推一次。
                self.service.claim(digest)
            elif digest.entries and self.service.claim(digest):
                self.show(digest)
            elif not digest.entries:
                self.timer.start(300_000)
        except StorageError:
            if self.dialog:
                self.dialog.summary.setText("暂时无法读取本机资料，请稍后重新打开。")

    def update_text(self):
        if not self.shown:
            return
        if self.shown.day != date.today():
            self.banner.hide()
            return
        text = f"每日简报  ·  {len(self.shown.entries)} 项值得关注"
        if self.window.page.session.scope.main:
            title = self.shown.entries[0].item.title
            text += "    " + self.banner.fontMetrics().elidedText(
                title, Qt.TextElideMode.ElideRight, 220
            )
        self.banner.setAccessibleName(text)
        self.banner.setText("  " + text.replace("&", "&&") + "   →")

    def show(self, digest):
        self.shown = digest
        self.update_text()
        self.banner.show()
        if self.window.isActiveWindow():
            self.timeout.start()
        if self.service.options().desktop_alerts:
            self.window.native_alert(
                "每日简报", f"今天有 {len(digest.entries)} 项值得关注", self.open
            )

    def open(self):
        if (
            not self.current()
            or self.window.worker
            or self.dialog
            or QApplication.activeModalWidget()
        ):
            return
        if self.window.isMinimized():
            self.window.showNormal()
        self.window.raise_()
        self.window.activateWindow()
        self.dismiss()
        self.dialog = panel = BriefingPanel(self.window)
        self.submit(False)
        panel.exec()
        target = panel.target
        panel.deleteLater()
        self.dialog = self.job = None
        if not self.closed:
            self.timer.start(1500)
        if target and self.current():
            self.follow(target)

    def configure(self, panel):
        if not self.current():
            return
        try:
            settings = BriefingSettings(panel, self.service.options(), self.window.local)
            try:
                if settings.exec() == QDialog.DialogCode.Accepted and self.current():
                    self.epoch += 1
                    self.service.configure(settings.values())
                    self.submit(False)
            finally:
                settings.deleteLater()
        except StorageError:
            panel.summary.setText("无法读写简报设置，请稍后重试。")

    def follow(self, item):
        """跳转沿用业务模块自己的权限和确认流程，不生成聊天消息。"""
        window = self.window
        key = item.ref.split(":", 1)[1]
        try:
            if item.kind == "notice":
                if window.notices.isHidden():
                    window.toggle_notices(refresh=False)
                window.notices.show_brief_item(key)
                return
            window.open_main()
            if not window.page.session.scope.main:
                return
            if item.kind == "task":
                window.show_tasks(selected=int(key))
            elif item.kind == "goal":
                panel = PortraitPanel(window, window.page.session.portrait)
                panel.filter.setCurrentIndex(panel.filter.findData("goal"))
                panel.reload(focus=key)
                panel.exec()
                panel.deleteLater()
                window.refresh()
        except StorageError:
            QMessageBox.warning(window, "暂时无法打开", "请稍后再查看这条记录。")
