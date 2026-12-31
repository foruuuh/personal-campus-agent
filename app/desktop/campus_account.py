"""校园账号中心。仅显式操作能提交密码，业务页面只续接原来的只读查询。"""

from dataclasses import dataclass

from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from app.desktop.menus import LineEdit, Menu
from app.desktop.school_verification import SchoolVerificationDialog
from app.desktop.dialogs import Panel, fill_account_menu
from app.desktop.theme import ACCENT, MUTED, CampusArt, glyph, icon, label, school_badge, tip_text
from app.services import CampusSystem, Credentials, SavedLogin, StorageError
from app.services.auth import ACCOUNT_ENTRY, AuthState, CampusAuthError, SessionExpired, SiteOffline
from app.services.accounts import credential_store_name


@dataclass(frozen=True, slots=True)
class UseSavedAccount:
    keep_session: bool


def _login_header(title):
    header = QFrame(objectName="loginHeader")
    header.setMinimumWidth(448)
    row = QHBoxLayout(header)
    row.setContentsMargins(26, 16, 10, 16)
    row.setSpacing(12)
    row.addWidget(school_badge(40))
    row.addWidget(label(title, role="pageTitle"))
    row.addStretch()
    art = CampusArt()
    art.setFixedSize(204, 66)
    row.addWidget(art)
    return header


def _login_option(title, hint, *, checked):
    group = QWidget()
    group.setToolTip(tip_text(hint))
    row = QHBoxLayout(group)
    row.setContentsMargins(0, 0, 0, 0)
    row.addWidget(label(title, 14), 1)
    toggle = QCheckBox(objectName="switch")
    toggle.setAccessibleName(title)
    toggle.setAccessibleDescription(hint)
    toggle.setChecked(checked)
    toggle.setCursor(Qt.CursorShape.PointingHandCursor)
    row.addWidget(toggle)
    return group, toggle


class LoginDialog(QDialog):
    """显示已保存的登录方式时，不读取密码，也不把回车绑定到登录。"""

    def __init__(self, parent, *, remembered=False, switching=False, identity=""):
        super().__init__(parent)
        self.setObjectName("campusLogin")
        self.setWindowTitle("切换校园账号" if switching else "登录校园账号")
        layout = QVBoxLayout(self)
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(_login_header(self.windowTitle()))
        body = QVBoxLayout()
        body.setContentsMargins(26, 20, 26, 24)
        body.setSpacing(14)
        layout.addLayout(body)

        can_persist = bool(credential_store_name())
        saved = remembered and not switching
        self.manual = QWidget()
        form = QVBoxLayout(self.manual)
        form.setContentsMargins(0, 0, 0, 0)
        form.setSpacing(7)
        name_row = QHBoxLayout()
        name_row.addWidget(label("校园账号", role="fieldLabel"))
        name_row.addStretch()
        if saved:
            self.back = QPushButton("返回已保存账号", objectName="loginLink")
            self.back.clicked.connect(lambda: self.set_manual(False))
            name_row.addWidget(self.back)
        elif identity:
            name_row.addWidget(label(f"当前账号  {identity}", 12, MUTED))
        form.addLayout(name_row)
        self.account = self.entry("学号或工号", "user")
        form.addWidget(self.account)
        form.addSpacing(5)
        form.addWidget(label("密码", role="fieldLabel"))
        self.password = self.entry("统一身份认证密码", "lock-simple")
        self.password.setEchoMode(LineEdit.EchoMode.Password)
        self.password.setInputMethodHints(
            Qt.InputMethodHint.ImhHiddenText
            | Qt.InputMethodHint.ImhSensitiveData
            | Qt.InputMethodHint.ImhNoPredictiveText
        )
        self.reveal = self.password.addAction(icon("eye"), LineEdit.ActionPosition.TrailingPosition)
        self.reveal.setCheckable(True)
        self.reveal.setText("显示密码")
        self.reveal.toggled.connect(self.show_password)
        form.addWidget(self.password)
        body.addWidget(self.manual)
        self.use_saved = None
        if saved:
            self.saved_card = QFrame(objectName="savedAccount")
            row = QHBoxLayout(self.saved_card)
            row.setContentsMargins(14, 14, 10, 14)
            row.setSpacing(12)
            row.addWidget(glyph("user-circle", ACCENT, 34))
            row.addWidget(label(identity or "已保存的校园账号", role="itemTitle"), 1)
            self.other = QPushButton("手动输入", objectName="loginLink")
            self.other.clicked.connect(lambda: self.set_manual(True))
            row.addWidget(self.other)
            body.addWidget(self.saved_card)
            self.use_saved = QPushButton("使用已保存账号登录", objectName="primary")
            self.use_saved.setToolTip(tip_text("仅在点击登录时使用已保存的密码。"))
            self.use_saved.clicked.connect(lambda: self.done(2))

        session_row, self.keep_session = _login_option(
            "保持登录", "重启时恢复有效会话。需要校方验证时由你本人继续。", checked=can_persist
        )
        remember_hint = "下次登录时无需输入密码"
        if saved:
            remember_hint += "。关闭并登录成功后，移除原先保存的密码。"
        self.remember_row, self.remember = _login_option(
            "记住密码", remember_hint, checked=saved and can_persist
        )
        options = QFrame(objectName="loginOptions")
        settings = QHBoxLayout(options)
        settings.setContentsMargins(14, 10, 12, 10)
        settings.setSpacing(18)
        settings.addWidget(session_row, 1)
        self.divider = QFrame(objectName="divider")
        settings.addWidget(self.divider)
        settings.addWidget(self.remember_row, 1)
        body.addWidget(options)
        if not can_persist:
            options.hide()
            options.setEnabled(False)
            body.addWidget(label("此设备仅支持本次登录。", 12, MUTED))

        actions = QHBoxLayout()
        actions.setSpacing(12)
        cancel = QPushButton("取消", objectName="loginCancel")
        cancel.setFixedWidth(100)
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        if self.use_saved:
            actions.addWidget(self.use_saved, 1)
        self.submit = QPushButton("确认切换" if switching else "登录", objectName="primary")
        self.submit.clicked.connect(self.accept)
        actions.addWidget(self.submit, 1)
        body.addSpacing(6)
        body.addLayout(actions)
        for btn in self.findChildren(QPushButton):
            btn.setAutoDefault(False)
            btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.account.textChanged.connect(self.validate)
        self.password.textChanged.connect(self.validate)
        self.validate()
        self.set_manual(not saved)

    def set_manual(self, manual):
        for control in (self.manual, self.account, self.password, self.submit):
            control.setVisible(manual)
        self.remember_row.setVisible(manual)
        self.divider.setVisible(manual)
        if self.use_saved:
            self.saved_card.setVisible(not manual)
            self.use_saved.setVisible(not manual)
        self.submit.setDefault(manual)
        if manual:
            self.account.setFocus()
        else:
            self.reveal.setChecked(False)
            self.account.clear()
            self.password.clear()
        self.layout().activate()

    @staticmethod
    def entry(title, symbol):
        field = LineEdit()
        field.setPlaceholderText(title)
        field.setAccessibleName(title)
        field.addAction(icon(symbol), LineEdit.ActionPosition.LeadingPosition)
        field.setMaxLength(256)
        field.setFixedHeight(42)
        return field

    def show_password(self, visible):
        self.password.setEchoMode(
            LineEdit.EchoMode.Normal if visible else LineEdit.EchoMode.Password
        )
        self.reveal.setText("隐藏密码" if visible else "显示密码")
        self.reveal.setIcon(icon("eye-slash" if visible else "eye"))

    def event(self, event):
        if event.type() == QEvent.Type.WindowDeactivate:
            self.reveal.setChecked(False)
        return super().event(event)

    def validate(self):
        self.submit.setEnabled(bool(self.account.text().strip() and self.password.text()))

    def ask(self) -> Credentials | UseSavedAccount | None:
        try:
            result = self.exec()
            if result == 2 and self.use_saved:
                return UseSavedAccount(self.keep_session.isChecked())
            if result == QDialog.DialogCode.Accepted and self.submit.isEnabled():
                return Credentials(
                    self.account.text().strip(),
                    self.password.text(),
                    self.remember.isChecked(),
                    keep_session=self.keep_session.isChecked(),
                )
            return None
        finally:
            self.password.clear()
            self.account.clear()
            self.deleteLater()


class VerificationDialog(Panel):
    def __init__(self, parent, image: bytes):
        super().__init__(parent, "输入学校验证码", "shield-check")
        self.info("请按下图输入验证码。取消后会停止本次登录。")
        preview = QLabel()
        preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        picture = QPixmap()
        picture.loadFromData(image)
        preview.setPixmap(picture)
        self.body.addWidget(preview)
        self.code = LineEdit()
        self.code.setPlaceholderText("验证码")
        self.code.setMaxLength(16)
        self.body.addWidget(self.code)
        self.buttons("继续登录")
        self.findChild(QPushButton, "primary").setDefault(True)


class PortalIdentityDialog(Panel):
    """仅在本机核对不同的登录账号与校方编号，不将姓名作为自动匹配依据。"""

    def __init__(self, parent, identity):
        # 只有认证服务核实校方身份一致后才会提供原账号，界面不自行推断关联。
        workspace = (getattr(identity, "workspace_label", "") or "").strip()
        super().__init__(
            parent, "使用已有校园账号" if workspace else "核对校园身份", "shield-check"
        )
        name = (identity.name or "").strip()
        portal = (identity.portal_label or "").strip()
        if not portal:
            self.info("校方未返回可核对的编号，请取消本次登录。")
        elif workspace:
            self.info("校方身份相同，确认后会共用原账号的聊天、待办和记忆。")
        elif name:
            self.info("登录账号与校方编号不同，请确认校方返回的姓名和编号是否属于你。")
        else:
            self.info("校方未返回姓名，请在本机核对校方编号。若无法判断是否属于你，请取消。")
        for title, value in (
            ("原账号", workspace),
            ("新登录名" if workspace else "登录账号", identity.login_label),
            ("校方编号", portal),
            ("校方姓名", name),
        ):
            if not value:
                continue
            row = QHBoxLayout()
            row.addWidget(label(title, 14, MUTED))
            # label 先设置纯文本模式，再接收外部返回的值。
            field = label("", 14, bold=True)
            field.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            field.setWordWrap(True)
            field.setText(value)
            row.addWidget(field, 1)
            self.body.addLayout(row)
        self.buttons("确认共用" if workspace else "是我本人")
        self.findChild(QPushButton, "primary").setEnabled(bool(portal))


class CampusAccountController(QObject):
    """管理全局账号操作。工作线程只发送结果和验证码，所有弹窗都在主线程。"""

    completed = Signal(object)
    challenge = Signal(object)
    restored = Signal(object, object)

    def __init__(self, window):
        super().__init__(window)
        self.window = window
        self.auth = window.service.auth
        self.job = self.owner = self.on_ready = self.verification = None
        self.dismissed = False
        self.completed.connect(self.finish, Qt.ConnectionType.QueuedConnection)
        self.challenge.connect(self.verify, Qt.ConnectionType.QueuedConnection)
        self.restored.connect(self._restored, Qt.ConnectionType.QueuedConnection)
        self._connections = {}
        self.startup = QTimer(self, singleShot=True)
        self.startup.timeout.connect(self.ensure_services)
        self.reconnect = QTimer(self, singleShot=True, interval=60_000)
        self.reconnect.timeout.connect(self._retry_offline)
        self._retried = False
        self.banner = QFrame(window, objectName="accountBanner")
        row = QHBoxLayout(self.banner)
        row.setContentsMargins(12, 4, 12, 4)
        self.message = QLabel(objectName="accountStatus")
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.message.setWordWrap(True)
        row.addWidget(self.message, 1)
        self.dismiss_error = QPushButton(icon("x", ACCENT), "", objectName="flat")
        self.dismiss_error.setAccessibleName("关闭账号提示")
        self.dismiss_error.setCursor(Qt.CursorShape.PointingHandCursor)
        self.dismiss_error.setFixedSize(26, 26)
        self.dismiss_error.clicked.connect(self.banner.hide)
        row.addWidget(self.dismiss_error)
        self.banner.hide()
        self.timeout = QTimer(self, singleShot=True)
        self.timeout.timeout.connect(self.banner.hide)

    def _retry_offline(self):
        self._retried = True
        self.ensure_services(retry_offline=True)

    def ensure_services(self, *, retry_offline=False):
        """只协调后台会话。与用户手动登录及其弹窗分开处理。"""
        window = self.window
        if self.job or window.closing or window.history is not window.service.history:
            return
        self.startup.stop()
        try:
            jobs = self.auth.ensure_services(window.workspace, retry_offline=retry_offline)
        except StorageError:
            self.notify("暂时无法读取校园会话，已暂停自动连接。", error=True)
            return
        for system, job in jobs.items():
            if self._connections.get(system) is job:
                continue
            self._connections[system] = job
            job.add_done_callback(lambda done, site=system: self._deliver(site, done))
        window.refresh_identity()
        window.notices.connection_changed()
        window.sports.connection_changed()

    def _deliver(self, system, job):
        # 关闭窗口或切换工作区后，旧线程不能再向已销毁的控制器发送信号。
        if self._connections.get(system) is job:
            self.restored.emit(system, job)

    def _restored(self, system, job):
        if self._connections.get(system) is not job:
            return
        del self._connections[system]
        window = self.window
        if window.closing or window.history is not window.service.history:
            return
        window.refresh_identity()
        panel = window.notices if system == CampusSystem.NOTICES else window.sports
        panel.connection_changed()
        try:
            message = job.result()
        except SiteOffline as exc:
            message = str(exc)
            if not self._retried and not self.job:
                if not self.reconnect.isActive():
                    self.reconnect.start()
                message += "稍后自动重连一次。"
        except CampusAuthError as exc:
            message = str(exc)
        except Exception:
            message = "自动连接已暂停，可在校园账号中手动恢复。"
        if message:
            if system == CampusSystem.NOTICES:
                panel.notify(message, error=True)
            else:
                panel.info.setText(message)

    def menu(self, control):
        menu = Menu(control)
        fill_account_menu(menu, self.auth, self.run)
        menu.exec(control.mapToGlobal(control.rect().bottomLeft()))
        menu.deleteLater()

    def notify(self, text, *, pending=False, error=False):
        self.timeout.stop()
        self.message.setText(text)
        self.dismiss_error.setVisible(error)
        self.banner.show()
        if not pending and not error:
            self.timeout.start(5000)

    def _available(self):
        if self.job or self.window.closing:
            return False
        if self.window.worker is not None:
            self.notify("请先结束当前对话请求。")
            return False
        if self.auth.account_status().busy:
            self.notify("校园服务正在处理请求，请稍后再试。")
            return False
        return True

    def ask_login(self, *, switching=False):
        state = self.auth.account_status()
        return LoginDialog(
            self.window,
            remembered=state.remembered,
            switching=switching,
            identity=state.label,
        ).ask()

    def run(self, action):
        if isinstance(action, CampusSystem):
            self.connect_service(action, None)
            return
        try:
            if not self._available():
                return
            if action == "restore":
                for system in (ACCOUNT_ENTRY, CampusSystem.NOTICES):
                    status = self.auth.status(system)
                    if status.recoverable and not status.connected and not status.waiting_for_sso:
                        self.connect_service(system, None)
                        return
                self.notify("没有可恢复的会话，请重新登录。")
                return
            if action in ("login", "switch"):
                system = ACCOUNT_ENTRY
                if action == "login":
                    for site in (ACCOUNT_ENTRY, CampusSystem.NOTICES):
                        status = self.auth.status(site)
                        if status.state == AuthState.OFFLINE and not status.waiting_for_sso:
                            system = site
                            break
                self._login(system, action)
                return
            if action not in ("logout", "forget"):
                return
            if (
                action == "forget"
                and QMessageBox.question(
                    self.window,
                    "退出并忘记账号",
                    "退出所有校园服务，移除本机保存的登录信息？本地资料将保留。",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                    QMessageBox.StandardButton.Cancel,
                )
                != QMessageBox.StandardButton.Yes
            ):
                return
            self._watch(self.auth.sign_out(forget=action == "forget"), action)
        except (CampusAuthError, StorageError) as exc:
            self.notify(str(exc), error=True)

    def connect_service(self, system, on_ready, *, owner=None):
        """仅由用户手动触发。优先用已有会话，登录完成后交给当前工作区续接。"""
        try:
            if self.window.closing or self.job:
                return
            status = self.auth.status(system)
            pending = self._connections.get(system)
            if pending and not pending.done() and not self.window.worker:
                # 用户在启动恢复期间点击了继续查询，复用同一个任务，回调只交付一次。
                self._watch(pending, "restore", system, owner, on_ready)
            elif status.connected:
                if on_ready and not self.auth.changing:
                    on_ready(self.window)
            elif not self._available():
                return
            elif status.recoverable:
                job = self.auth.connect(system, challenge=self.challenge.emit)
                self._watch(job, "restore", system, owner, on_ready)
            else:
                self._login(system, "connect", owner, on_ready)
        except (CampusAuthError, StorageError) as exc:
            self.notify(str(exc), error=True)

    def _login(self, system, action, owner=None, on_ready=None):
        credentials = self.ask_login(switching=action == "switch")
        if not credentials or not self._available():
            return
        options = {}
        if isinstance(credentials, UseSavedAccount):
            options["keep_session"] = credentials.keep_session
            credentials = SavedLogin.USE
        job = self.auth.sign_in(system, credentials, challenge=self.challenge.emit, **options)
        self._watch(job, action, system, owner, on_ready)

    def _watch(self, job, action, system=None, owner=None, on_ready=None):
        if job is None:
            self.notify("校园服务正在处理请求，请稍后再试。")
            return
        self.job, self.action, self.system = job, action, system
        self.owner, self.on_ready = owner, on_ready
        self.dismissed = False
        self.startup.stop()
        if action == "restore":
            self._connections.pop(system, None)
        else:
            self._connections.clear()
        if self.window.payment_window and action != "restore":
            self.window.payment_window.reject()
        if owner is not None:
            owner.connecting(job)
        self.window.refresh_identity()
        message = {
            "restore": "正在连接校园服务…",
            "logout": "正在退出…",
            "forget": "正在退出…",
        }.get(action, "正在验证校园账号…")
        self.notify(message, pending=True)
        job.add_done_callback(self.completed.emit)

    def dismiss(self, owner):
        """离开业务页后不再拉回该页，也不注销其他页面正在使用的身份。"""
        if owner is not self.owner or self.job is None:
            return
        self._cancel_continuation()
        owner.connecting(None)

    def shutdown(self):
        """解除一次性续接动作，唤醒正在等验证码的认证线程。客户端由服务层释放。"""
        self.startup.stop()
        self.reconnect.stop()
        self._connections.clear()
        self._cancel_continuation()

    def _cancel_continuation(self):
        self.dismissed = True
        self.on_ready = self.owner = None
        if self.verification:
            self.verification.reject()

    def verify(self, event):
        view = getattr(event, "view", None)
        if view is not None and view.finished:
            return
        if (
            isinstance(self.verification, SchoolVerificationDialog)
            and self.verification.view.finished
        ):
            self.verification.accept()
        job = self.job

        def active():
            return (
                job is not None
                and job is self.job
                and not job.done()
                and not self.dismissed
                and not self.window.closing
                and event.system == self.system
            )

        if not active() or self.verification:
            self.auth.respond(event, None)
            return
        self.window.refresh_identity()
        if view is not None:
            dialog = SchoolVerificationDialog(self.window, view)
            self.verification = dialog

            def closed():
                if self.verification is dialog:
                    self.verification = None
                if not view.finished:
                    view.cancel()
                if active():
                    text = "正在取消验证…" if view.cancelled else "正在核对校方登录结果…"
                    self.notify(text, pending=True)
                    self.window.refresh_identity()
                dialog.deleteLater()

            dialog.finished.connect(closed)
            dialog.open()
            return
        identity = getattr(event, "identity", None)
        if identity is not None:
            dialog = PortalIdentityDialog(self.window, identity)
        else:
            dialog = VerificationDialog(self.window, event.image)
        self.verification = dialog

        def done(result):
            if self.verification is not dialog:
                return
            accepted = result == QDialog.DialogCode.Accepted and active()
            if identity is not None:
                answer = True if accepted else None
            else:
                answer = dialog.code.text().strip() if accepted else None
                dialog.code.clear()
            self.verification = None
            dialog.deleteLater()
            self.auth.respond(event, answer)

        dialog.finished.connect(done)
        dialog.open()

    def finish(self, job):
        if job is not self.job:
            return
        self.job = None
        if self.verification:
            self.verification.reject()
        owner, on_ready = self.owner, self.on_ready
        self.owner = self.on_ready = None
        if self.window.closing:
            return
        error = ""
        warning = ""
        expired = False
        try:
            warning = job.result()
        except (CampusAuthError, StorageError) as exc:
            error = str(exc) or "校园服务连接失败。"
            expired = isinstance(exc, SessionExpired)
        except Exception:
            error = "未能完成账号操作，请检查校园账号状态。"
        if owner is not None:
            owner.connecting(None, error)
        self.banner.hide()
        window = self.window.apply_workspace()
        window.refresh_identity()
        window.notices.update_schedule()
        window.notices.update_login()
        window.sports.update_login()
        if error:
            # 只有用户刚点击连接，且校方明确要求重新验证，才显示登录框。
            if (
                expired
                and self.action == "restore"
                and not self.dismissed
                and window is self.window
            ):
                try:
                    if self._available():
                        self._login(self.system, "connect", owner, on_ready)
                except (CampusAuthError, StorageError) as exc:
                    self.notify(str(exc), error=True)
            else:
                window.campus_account.notify(error, error=True)
            return
        if self.action in ("switch", "logout", "forget"):
            window.booking_alert.hide()
            window.booking_poll = None
        if self.action in ("login", "switch"):
            window.open_main()
        if on_ready:
            on_ready(window)
        if self.action not in ("logout", "forget"):
            window.campus_account.ensure_services()
        if warning:
            window.campus_account.notify(warning)
        elif not self.dismissed:
            window.campus_account.notify(
                {
                    "restore": "已连接校园服务",
                    "connect": "已连接校园服务",
                    "login": "已登录校园账号",
                    "switch": "已切换校园账号",
                    "logout": "已退出校园账号",
                    "forget": "已退出并清除本机登录信息",
                }[self.action]
            )
