"""以临时数据库和模拟学校会话测试桌面收件箱，不访问网络或模型。"""

import os
from threading import Event, get_ident
from unittest.mock import MagicMock, Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("qtawesome")
pytest.importorskip("playwright.sync_api")
pytest.importorskip("bs4")

from app.campus.szu import BoardError, NoticeDetail, NoticePreview
from app.campus.szu.auth import Credentials
from app.db.database import open_database
from app.desktop import notice_worker
from app.desktop.notice_panel import PAGE_SIZE, NoticeRow
from app.desktop.window import Window
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox


def until(condition):
    for _ in range(300):
        QTest.qWait(10)
        if condition():
            return
    pytest.fail("等待界面状态超时")


def rows(panel):
    return panel.scroll.widget().findChildren(NoticeRow)


@pytest.fixture(scope="module")
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def ui(qt, tmp_path, monkeypatch):
    client = MagicMock()
    client.__enter__.return_value = client
    client.get_latest.return_value = [
        NoticePreview(notice_id="3", category="学术讲座", title="视觉学习 100%", location="粤海"),
        NoticePreview(notice_id="2", category="学术讲座", title="科研分享", event_time="周三"),
        NoticePreview(notice_id="1", category="教务教学", title="课程通知"),
    ]
    client.get_notices.side_effect = lambda name: [
        i for i in client.get_latest.return_value if i.category == name
    ]
    client.get_detail.side_effect = lambda i: NoticeDetail(
        notice_id=i.notice_id,
        body='正文 <img src="https://invalid.example/"> & 文本',
        publisher="模拟学院",
    )
    factory = Mock(return_value=client)
    monkeypatch.setattr(notice_worker, "SZUNoticeClient", factory)
    with open_database(tmp_path / "campus.db") as sessions:
        window = Window(sessions, local=True)
        monkeypatch.setattr(window.notices, "ask_login", lambda: Credentials("demo", "temporary"))
        window.show()
        QTest.qWait(20)
        try:
            yield window, window.notices, client, factory
        finally:
            window.close()
            until(lambda: window.notices.worker is None)
            window.deleteLater()
            QTest.qWait(10)


def test_offline_open_responsive_close_preserves_chat_and_draft(ui):
    w, panel, _, factory = ui
    w.compose("尚未发送的草稿")
    page = w.page
    w.notice_btn.click()
    QTest.qWait(20)
    assert w.content.isVisible() and panel.isVisible() and panel.login.isVisible()
    assert panel.geometry().left() >= w.content.geometry().right()
    assert not w.notice_badge.isVisible()
    w.resize(842, 606)
    QTest.qWait(30)
    assert w.inbox_header.isVisible() and not w.content.isVisible()
    assert not w.share_btn.isVisible()
    assert panel.login.visibleRegion().boundingRect().height() == panel.login.height()
    panel.close_button.click()
    assert w.content.isVisible() and not panel.isVisible()
    assert w.page is page and w.pages.count() == 1 and w.editor.toPlainText() == "尚未发送的草稿"
    factory.assert_not_called()


def test_sync_read_refresh_and_cached_read_use_one_session(ui):
    w, panel, client, factory = ui
    threads = []
    client.login.side_effect = lambda **_: threads.append(get_ident())
    w.notice_btn.click()
    panel.login.click()
    panel.sync()
    until(lambda: not panel.busy)
    assert threads and threads[0] != get_ident()
    assert len(rows(panel)) == 3 and w.notice_badge.text() == "3"
    assert "新增 3 条" in panel.summary.text()
    client.get_detail.assert_not_called()
    client.get_latest.assert_called_once()
    rows(panel)[0].click()
    until(lambda: not panel.busy)
    assert w.notice_badge.text() == "2" and panel.current.notice_id == "3"
    assert "<img src=" in panel.article.toPlainText()
    assert w.editor.toPlainText() == "" and w.page.memory.turn_count == 0
    panel.refresh_detail()
    until(lambda: not panel.busy)
    assert client.get_detail.call_count == 2
    panel.toggle.click()
    assert w.notice_badge.text() == "3"
    panel.back.click()
    panel.sync_btn.click()
    until(lambda: not panel.busy)
    assert "新增 0 条" in panel.summary.text() and client.get_notices.call_count == 6
    w.notice_btn.click()
    assert panel.ready and panel.isHidden()
    client.__exit__.assert_not_called()
    panel.stop()  # 显式结束会话，缓存仍可离线打开。
    until(lambda: panel.worker is None)
    client.__exit__.assert_called_once()
    w.notice_btn.click()
    panel.tabs.button(2).click()
    assert len(rows(panel)) == 1
    rows(panel)[0].click()
    assert panel.current.notice_id == "3" and w.notice_badge.text() == "2"
    factory.assert_called_once()
    client.login.assert_called_once()


def test_filters_bulk_mark_only_filtered_rows_and_unread_toggle(ui, monkeypatch):
    w, panel, client, factory = ui
    panel.inbox.sync(client)
    w.notice_btn.click()
    panel.category.setCurrentText("学术讲座")
    assert len(rows(panel)) == 2
    for term in ["周三", "粤海", "%"]:
        panel.search.setText(term)
        until(lambda: not panel.debounce.isActive())
        assert len(rows(panel)) == 1
    confirm = Mock(side_effect=[QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes])
    monkeypatch.setattr(QMessageBox, "question", confirm)
    panel.mark_all.click()
    assert w.notice_badge.text() == "3"
    panel.mark_all.click()
    assert w.notice_badge.text() == "2"
    assert panel.inbox.unread_count(category="教务") == 1
    assert panel.inbox.unread_count(category="讲座") == 1
    panel.tabs.button(1).click()
    assert not rows(panel) and not panel.mark_all.isEnabled()
    panel.tabs.button(0).click()
    rows(panel)[0].toggle.click()
    assert w.notice_badge.text() == "3" and not panel.current
    panel.search.clear()
    panel.category.setCurrentIndex(0)
    panel.mark_all.setFocus()
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    panel.mark_all.click()
    assert not w.notice_badge.isVisible()
    factory.assert_not_called()


def test_paging_and_reopen_restore_badge(ui):
    w, panel, client, _ = ui
    client.get_latest.return_value = [
        NoticePreview(notice_id=str(i), category="学术讲座", title="很长的公文标题" * 8)
        for i in range(PAGE_SIZE + 1)
    ]
    panel.inbox.sync(client)
    w.notice_btn.click()
    QTest.qWait(40)
    assert len(rows(panel)) == PAGE_SIZE and panel.next.isEnabled()
    assert rows(panel)[0].height() > 80
    panel.tabs.button(1).click()
    panel.next.click()
    assert len(rows(panel)) == 1 and not panel.next.isEnabled()
    rows(panel)[0].toggle.click()
    assert panel.offset == 0 and len(rows(panel)) == PAGE_SIZE
    other = Window(w.sessions, local=True)
    try:
        assert other.notice_badge.text() == str(PAGE_SIZE) and not other.notices.worker
    finally:
        other.close()
        other.deleteLater()


def test_partial_sync_and_detail_failure_allow_retry(ui):
    w, panel, client, factory = ui

    def section(name):
        if name == "学术讲座":
            raise BoardError("栏目暂不可用")
        return []

    client.get_notices.side_effect = section
    w.notice_btn.click()
    panel.login.click()
    until(lambda: not panel.busy)
    assert "学术讲座" in panel.message.text() and len(rows(panel)) == 3
    client.get_detail.side_effect = RuntimeError("secret credentials")
    rows(panel)[0].click()
    until(lambda: not panel.busy)
    assert "secret" not in panel.message.text()
    assert not panel.current and w.notice_badge.text() == "3"
    client.get_detail.side_effect = lambda i: NoticeDetail(notice_id=i.notice_id, body="重试成功")
    rows(panel)[0].click()
    until(lambda: not panel.busy)
    assert "重试成功" in panel.article.toPlainText() and client.login.call_count == 2
    assert factory.call_count == 2


@pytest.mark.parametrize("close_app", [False, True])
def test_cancel_while_logging_in_keeps_gui_responsive_and_closes_worker(ui, close_app):
    w, panel, client, factory = ui
    started = Event()

    def login(**kwargs):
        interrupted = factory.call_args.kwargs["cancelled"]
        started.set()
        while not interrupted():
            if release.wait(0.01):
                return

    release = Event()
    client.login.side_effect = login
    w.notice_btn.click()
    panel.login.click()
    try:
        until(started.is_set)
        w.editor.setFocus()
        QTest.keyClicks(w.editor, "draft")
        assert w.editor.toPlainText() == "draft" and panel.busy
        if close_app:
            w.close()
        else:
            panel.close_button.click()
        until(lambda: panel.worker is None)
        assert not panel.isVisible() and w.isVisible() != close_app
        client.__exit__.assert_called_once()
        client.get_latest.assert_not_called()
    finally:
        release.set()


def enable_schedule(panel):
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QComboBox

    def save():
        dialog = QApplication.activeModalWidget()
        period = dialog.findChild(QComboBox)
        period.setCurrentIndex(period.findData(30))
        dialog.accept()

    QTimer.singleShot(20, save)
    panel.settings_btn.click()
    assert panel.prefs.interval == 30


def test_scheduled_sync_while_collapsed_recommends_new_matches_once(ui):
    w, panel, client, factory = ui
    w.page.memory.portrait.edit(
        scene="study", category="interest", value="视觉学习", local_only=False
    )
    w.notice_btn.click()
    enable_schedule(panel)
    panel.scheduled_sync()
    assert not panel.timer.isActive()
    factory.assert_not_called()
    panel.login.click()
    until(lambda: not panel.busy)
    assert panel.timer.interval() == 30 * 60_000 and not w.alert.isVisible()
    panel.close_button.click()
    assert panel.timer.isActive() and not panel.isVisible()
    client.get_latest.return_value.extend(
        [
            NoticePreview(notice_id="4", category="学术讲座", title="视觉学习新讲座"),
            NoticePreview(notice_id="5", category="学术讲座", title="听力练习"),
        ]
    )
    panel.timer.start(20)
    until(lambda: w.alert.isVisible())
    assert not panel.isVisible() and "1 条" in w.alert.text() and "视觉" not in w.alert.text()
    assert w.notice_badge.text() == "5" and not w.tray
    w.alert.click()
    assert panel.isVisible() and panel.tabs.checkedId() == 3 and len(rows(panel)) == 2
    assert panel.matches["4"] == "兴趣 · 视觉学习"
    panel.scheduled_sync()
    until(lambda: not panel.busy)
    assert not w.alert.isVisible()
    assert client.get_latest.call_count == 3
    client.login.assert_called_once()
    panel.stop()
    until(lambda: panel.worker is None)
    assert not panel.timer.isActive()
    other = Window(w.sessions, local=True)
    try:
        assert other.notices.prefs.interval == 30 and not other.notices.timer.isActive()
    finally:
        other.close()
        other.deleteLater()
    factory.assert_called_once()


def test_expired_login_pauses_timer_no_dialog_resets_on_manual_retry(ui):
    from queue import Queue

    from app.campus.szu import LoginRequired

    w, panel, client, factory = ui
    w.notice_btn.click()
    enable_schedule(panel)
    panel.login.click()
    until(lambda: not panel.busy)
    client.get_latest.side_effect = LoginRequired("登录失效")
    panel.scheduled_sync()
    until(lambda: not panel.busy)
    assert not panel.timer.isActive() and not panel.ready
    assert "登录失效" in panel.message.text() and panel.inbox.count() == 3
    panel.scheduled_sync()
    reply = Queue()
    panel.agent_refresh(reply)
    assert "本地" in reply.get_nowait()
    factory.assert_called_once()
    client.get_latest.side_effect = None
    panel.sync_btn.click()
    until(lambda: not panel.busy)
    assert panel.ready and panel.timer.isActive() and client.login.call_count == 2


def test_temporary_outage_retries_next_tick_in_same_session(ui):
    w, panel, client, factory = ui
    w.notice_btn.click()
    enable_schedule(panel)
    panel.login.click()
    until(lambda: not panel.busy)
    client.get_latest.side_effect = BoardError("网络暂时不可用。")
    panel.scheduled_sync()
    until(lambda: not panel.busy)
    assert panel.ready and panel.timer.isActive() and "下个同步周期" in panel.message.text()
    client.get_latest.side_effect = None
    panel.timer.start(10)
    until(lambda: client.get_latest.call_count == 3 and not panel.busy)
    assert panel.timer.isActive() and panel.inbox.count() == 3
    factory.assert_called_once()
    client.login.assert_called_once()


def test_chat_worker_refresh_uses_existing_session_and_keeps_visible_list(ui, monkeypatch):
    import sys
    from types import SimpleNamespace

    from app.tool_calling import run_with_tools

    w, panel, client, factory = ui
    w.notice_btn.click()
    panel.login.click()
    until(lambda: not panel.busy)
    client.get_latest.return_value.append(
        NoticePreview(notice_id="8", category="学术讲座", title="量子光学新讲座")
    )

    def request(messages, tool_choice):
        if messages[-1]["role"] == "tool":
            assert "量子光学新讲座" in messages[-1]["content"]
            return {"content": "已查到讲座。"}
        assert "量子光学新讲座" not in str(messages)
        return {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "list",
                    "type": "function",
                    "function": {
                        "name": "search_szu_notices",
                        "arguments": '{"refresh":true,"category":"讲座"}',
                    },
                }
            ],
        }

    def generate(messages, *, tools, on_delta):
        return run_with_tools(messages, request, tools=tools)

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    w.model = "测试模型"
    w.local = w.recall = w.extract = False
    w.refresh()
    w.compose("刷新一下公文通，有什么新讲座？")
    w.submit()
    worker = w.worker
    until(lambda: w.worker is None)
    assert "量子光学新讲座" in worker.answer and "已同步公文通" in worker.answer
    assert w.page.memory.get_messages()[-1]["content"] == worker.answer
    assert panel.inbox.unread_count() == 4
    assert client.get_latest.call_count == 2 and client.login.call_count == 1
    factory.assert_called_once()


@pytest.fixture
def vault(monkeypatch):
    from app.desktop import notice_account

    secrets = {}
    keyring = Mock()
    keyring.get_password.side_effect = lambda service, ref: secrets.get((service, ref))
    keyring.set_password.side_effect = lambda service, ref, value: secrets.update(
        {(service, ref): value}
    )
    keyring.delete_password.side_effect = lambda service, ref: secrets.pop((service, ref))
    monkeypatch.setattr(notice_account, "_keychain", lambda: keyring)
    return keyring


def test_native_account_dialog_uses_mask_and_requires_explicit_consent(ui):
    from app.desktop.notice_account import LoginDialog
    from PySide6.QtCore import QTimer
    from PySide6.QtWidgets import QLineEdit

    _, panel, _, factory = ui
    dialog = LoginDialog(panel)
    assert not dialog.remember.isChecked() and not dialog.submit.isEnabled()
    assert dialog.password.echoMode() == QLineEdit.EchoMode.Password
    dialog.account.setText("  mock-user  ")
    dialog.password.setText(" demo-secret ")
    QTimer.singleShot(0, dialog.submit.click)
    login = dialog.ask()
    assert login == Credentials("mock-user", " demo-secret ")
    assert "secret" not in repr(login) and "mock-user" not in repr(login)
    assert not dialog.account.text() and not dialog.password.text()
    factory.assert_not_called()


def test_remember_and_restart_then_forget_with_no_browser(ui, vault, monkeypatch):
    from app.desktop.notice_panel import NoticePanel

    w, panel, client, factory = ui
    login = Credentials("mock-user", "mock-password", True)
    monkeypatch.setattr(panel, "ask_login", lambda: login)
    w.notice_btn.click()
    enable_schedule(panel)
    panel.sync()
    until(lambda: panel.ready and not panel.busy)
    assert factory.call_args.kwargs["headless"] is True
    assert client.login.call_args.kwargs["credentials"] == login
    vault.set_password.assert_called_once()
    ref = panel.inbox.options().login_ref
    assert ref and "mock" not in ref
    panel.stop()
    until(lambda: panel.worker is None)
    monkeypatch.setattr(NoticePanel, "ask_login", lambda _: pytest.fail("重启不应该弹窗"))
    other = Window(w.sessions, local=True)
    p = other.notices
    try:
        until(lambda: p.ready and not p.busy)
        assert p.isHidden() and p.timer.isActive()
        assert factory.call_count == 2 and client.login.call_count == 2
        assert client.login.call_args.kwargs["captcha"] is None
        assert client.login.call_args.kwargs["credentials"] == login
        vault.get_password.assert_called_once()
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        p.forget()
        until(lambda: not p.busy)
        assert not p.inbox.options().login_ref and not p.ready and not p.timer.isActive()
        vault.delete_password.assert_called_once()
        assert p.inbox.count() == 3
    finally:
        other.close()
        until(lambda: p.worker is None)
        other.deleteLater()


def test_unverified_credentials_and_cancel_never_persist(ui, vault, monkeypatch):
    from app.campus.szu import LoginRequired

    w, panel, client, factory = ui
    w.notice_btn.click()
    monkeypatch.setattr(panel, "ask_login", lambda: None)
    panel.sync()
    assert not panel.busy
    factory.assert_not_called()
    monkeypatch.setattr(panel, "ask_login", lambda: Credentials("mock", "invalid", True))
    client.login.side_effect = LoginRequired("学校未通过登录验证")
    panel.sync()
    until(lambda: not panel.busy)
    client.login.assert_called_once()
    vault.set_password.assert_not_called()
    client.get_latest.assert_not_called()
    assert not panel.inbox.options().login_ref and not panel.ready
    assert not panel.timer.isActive() and "invalid" not in panel.message.text()


def test_keychain_write_denied_does_not_prevent_one_time_sync(ui, vault, monkeypatch):
    w, panel, _client, _ = ui
    vault.set_password.side_effect = RuntimeError("mock-secret")
    monkeypatch.setattr(panel, "ask_login", lambda: Credentials("example", "mock-secret", True))
    w.notice_btn.click()
    panel.sync()
    until(lambda: not panel.busy)
    assert panel.ready and panel.inbox.count() == 3
    assert not panel.inbox.options().login_ref
    assert "钥匙串" in panel.message.text() and "mock-secret" not in panel.message.text()


def test_background_expiry_renews_once_then_pauses(ui, vault, monkeypatch):
    from queue import Queue

    from app.campus.szu import LoginRequired

    w, panel, client, factory = ui
    w.notice_btn.click()
    enable_schedule(panel)
    monkeypatch.setattr(panel, "ask_login", lambda: Credentials("example", "test", True))
    panel.sync()
    until(lambda: panel.ready)
    client.get_latest.side_effect = LoginRequired("登录失效")
    panel.scheduled_sync()
    until(lambda: not panel.busy)
    assert not panel.ready and not panel.timer.isActive()
    assert client.login.call_count == 2
    assert client.login.call_args.kwargs["captcha"] is None
    reply = Queue()
    panel.agent_refresh(reply)
    assert "本地" in reply.get_nowait() and factory.call_count == 2


def test_native_verify_cancel_stops_login_without_sync(ui, vault, monkeypatch):
    from app.campus.szu import LoginRequired

    w, panel, client, _ = ui
    monkeypatch.setattr(panel, "ask_login", lambda: Credentials("example", "mock", True))

    def login(*, captcha, **kw):
        if not captcha(b"test image"):
            raise LoginRequired("已取消验证")
        pytest.fail("取消后不应继续")

    client.login.side_effect = login
    w.notice_btn.click()
    panel.sync()
    until(lambda: panel.verification is not None)
    panel.verification.reject()
    until(lambda: not panel.busy)
    assert "已取消" in panel.message.text()
    client.get_latest.assert_not_called()
    vault.set_password.assert_not_called()


def test_restore_from_saved_login_on_chat_refresh_without_timer(ui, vault):
    from queue import Queue

    from app.desktop.notice_account import LoginStore
    from app.desktop.notice_panel import NoticePanel

    _, panel, client, factory = ui
    LoginStore(panel.inbox).save(Credentials("example", "mock", True))
    other = NoticePanel(panel.inbox.sessions)
    try:
        assert not other.timer.isActive() and not other.worker
        waiter = Queue()
        other.agent_refresh(waiter)
        until(lambda: not other.busy)
        assert "已同步" in waiter.get_nowait()
        assert client.login.call_args.kwargs["captcha"] is None
        assert factory.call_args.kwargs["headless"] is True
    finally:
        other.stop()
        until(lambda: other.worker is None)
        other.deleteLater()


def test_agent_peeks_uncached_body_on_worker_without_opening_or_marking_read(ui, monkeypatch):
    import sys
    from types import SimpleNamespace

    from app.desktop import dialogs
    from app.tool_calling import run_with_tools

    w, panel, client, factory = ui
    w.notice_btn.click()
    panel.login.click()
    until(lambda: not panel.busy)
    # 手动登录，不记住密码，不开定时同步，收起侧栏再从主聊天读正文。
    assert not panel.prefs.login_ref and not panel.timer.isActive()
    panel.close_button.click()
    assert panel.isHidden() and panel.ready and not panel.stopping
    initial = panel.views.currentWidget()
    approval = Mock(return_value=True)
    monkeypatch.setattr(dialogs, "confirm", approval)
    calls = []

    def request(messages, tool_choice):
        calls.append(messages)
        if len(calls) == 3:
            return {"content": "这是一场视觉学习研讨会。"}
        name, args = [("search_szu_notices", '{"keyword":"视觉"}'), ("get_notice_detail", "{}")][
            len(calls) - 1
        ]
        return {
            "role": "assistant",
            "tool_calls": [
                {"id": name, "type": "function", "function": {"name": name, "arguments": args}}
            ],
        }

    def generate(messages, *, tools, on_delta):
        return run_with_tools(messages, request, tools=tools)

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    w.model = "测试模型"
    w.local = w.recall = w.extract = False
    w.refresh()
    w.compose("简单说说视觉学习的那场讲座")
    w.submit()
    worker = w.worker
    until(lambda: w.worker is None)
    assert not worker.failed and "视觉学习研讨会" in worker.answer
    assert "invalid.example" not in str(calls[:-1]) and "invalid.example" in str(calls[-1])
    approval.assert_not_called()
    assert w.page.memory.get_messages()[-1]["content"] == worker.answer
    assert panel.inbox.unread_count() == 3 and panel.inbox.cached_body("3")
    assert panel.views.currentWidget() == initial and not panel.busy
    client.get_detail.assert_called_once()
    client.login.assert_called_once()
    factory.assert_called_once()


def test_detail_after_expiry_and_explicit_stop_does_not_reopen_login(ui, monkeypatch):
    from queue import Queue

    from app.campus.szu import LoginRequired
    from app.campus.szu.schemas import DetailFetch

    w, panel, client, factory = ui
    w.notice_btn.click()
    panel.login.click()
    until(lambda: not panel.busy)
    panel.close_button.click()
    monkeypatch.setattr(panel, "ask_login", lambda: pytest.fail("不应弹出交互式登录"))
    client.get_detail.side_effect = LoginRequired("登录已失效")
    result = Queue()
    panel.agent_detail("3", result)
    until(lambda: not panel.busy)
    assert result.get_nowait() is DetailFetch.LOGIN_REQUIRED
    assert not panel.ready and panel.inbox.unread_count() == 3
    panel.stop()
    until(lambda: panel.worker is None)
    panel.agent_detail("3", result)
    assert result.get_nowait() is DetailFetch.LOGIN_REQUIRED
    client.get_detail.assert_called_once()
    client.login.assert_called_once()
    factory.assert_called_once()
