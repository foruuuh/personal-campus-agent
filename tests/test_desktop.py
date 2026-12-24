"""桌面应用集成测试。使用无屏幕 Qt 平台、模拟模型和临时 SQLite。"""

import json
import os
import sys
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("qtawesome")

from app.db.database import open_database
from app.desktop import dialogs
from app.desktop.runtime import TurnWorker
from app.desktop.widgets import RichAnswer, Suggestion
from app.desktop.window import Window
from app.memory.schemas import LiveExtraction
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLabel, QMessageBox, QPushButton
from sqlalchemy.exc import SQLAlchemyError


@pytest.fixture(scope="module")
def qt():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def ui(qt, tmp_path, monkeypatch):
    client = SimpleNamespace(
        request_extraction=Mock(
            return_value=LiveExtraction(intent="none", candidates=[], decisions={})
        ),
        generate_reply=Mock(return_value="**模拟回复**"),
    )
    monkeypatch.setitem(sys.modules, "app.llm.client", client)
    with open_database(tmp_path / "test.db") as sessions:
        window = Window(sessions, "测试模型")
        window.show()
        QTest.qWait(10)
        try:
            yield window, client
        finally:
            window.close()
            if window.worker:
                window.worker.wait(2000)
            QTest.qWait(20)
            window.deleteLater()


def finish(window):
    for _ in range(250):
        QTest.qWait(10)
        if not window.worker:
            return
    pytest.fail("后台任务未结束")


def test_campus_theme_keeps_emblem_and_header_aligned_in_compact_mode(ui):
    from app.desktop.theme import ACCENT
    from PySide6.QtGui import QPalette
    from PySide6.QtSvgWidgets import QSvgWidget

    w, _ = ui
    assert not w.windowIcon().pixmap(128, 128).isNull()
    assert w.palette().color(QPalette.ColorRole.Link).name() == ACCENT
    assert w.page.widget(0).findChild(QSvgWidget).renderer().isValid()
    w.resize(842, 606)
    QTest.qWait(15)
    w.page.add_text("测试回复", sender="校园助手")
    badges = [item for item in w.findChildren(QLabel) if item.accessibleName() == "深圳大学校徽"]
    assert len(badges) == 2
    assert all(not item.pixmap().isNull() for item in badges)
    assert w.chat_header.height() == w.inbox_header.height() == w.shuttle.remind.parent().height()
    assert w.new_btn.geometry().bottom() < w.home_btn.geometry().top()
    assert w.memory_btn.geometry().bottom() < w.settings_btn.geometry().top()


def test_local_commands_cannot_contact_model(ui):
    w, client = ui
    w.local = True
    w.refresh()
    w.compose("不要发给模型")
    w.submit()
    assert w.status.isVisible() and w.worker is None
    w.compose("/profile 测试学生 音乐 3")
    w.submit()
    finish(w)
    assert w.page.memory.get_profile().major == "音乐"
    assert w.page.memory.turn_count == 0
    client.request_extraction.assert_not_called()
    client.generate_reply.assert_not_called()


def test_editor_and_suggestions_only_submit_on_enter(ui):
    w, client = ui
    w.findChildren(Suggestion)[0].click()
    assert w.editor.toPlainText() and not w.worker
    QTest.keyClick(w.editor, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    assert "\n" in w.editor.toPlainText() and not w.worker
    QTest.keyClick(w.editor, Qt.Key.Key_Return)
    finish(w)
    client.generate_reply.assert_called_once()
    assert "模拟回复" in w.page.findChild(RichAnswer).toPlainText()
    assert w.page.memory.turn_count == 1


def test_pages_keep_separate_context_and_share_local_profile(ui, monkeypatch):
    w, client = ui
    w.page.memory.set_basic_profile("甲", "物理", 2)
    w.compose("你好")
    w.submit()
    finish(w)
    first = w.page
    w.compose("未发送草稿")
    w.new_chat()
    assert w.page is not first and not w.editor.toPlainText()
    assert w.page.memory.turn_count == 0 and w.page.memory.get_profile().name == "甲"
    w.compose("另一轮问题")
    w.submit()
    finish(w)
    assert "模拟回复" not in str(client.generate_reply.call_args.args)
    w.chats.setCurrentRow(0)
    assert w.page is first and w.editor.toPlainText() == "未发送草稿"
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    w.clear_chat(delete=True)
    assert w.pages.count() == 1 and w.page.memory.turn_count == 1
    w.clear_chat()
    assert w.page.memory.turn_count == 0 and w.page.memory.get_profile().name == "甲"
    assert w.page.currentIndex() == 0 and not w.page.records


@pytest.mark.parametrize("decision", ["确认保存", "取消"])
def test_real_preview_and_write(ui, qt, decision_json, decision):
    w, client = ui
    raw = json.loads(decision_json(("我叫西西", {"name": "西西"})))
    client.request_extraction.return_value = LiveExtraction(**raw, intent="facts")
    seen = []
    timer = QTimer()

    def click():
        dialog = qt.activeModalWidget()
        if dialog:
            seen.append(dialog.windowTitle())
            for btn in dialog.findChildren(QPushButton):
                if btn.text() == decision:
                    btn.click()
                    return
            dialog.reject()

    timer.timeout.connect(click)
    timer.start(15)
    w.compose("我叫西西")
    w.submit()
    finish(w)
    timer.stop()
    assert seen == ["请核对本次操作"]
    assert bool(w.page.memory.get_profile()) == (decision == "确认保存")
    assert "西西" not in w.page.records[0]
    client.generate_reply.assert_not_called()


def test_personal_profile_read_without_prompt_then_local_only(ui, monkeypatch):
    w, client = ui
    w.page.memory.set_basic_profile("小溪", "物理", 2)
    check = Mock(return_value=False)
    monkeypatch.setattr(dialogs, "confirm", check)
    w.compose("我叫什么名字？")
    w.submit()
    finish(w)
    check.assert_not_called()
    assert "小溪" in str(client.generate_reply.call_args.args[0])
    from app.db.claims import SharePolicy

    name = next(c for c in w.page.memory.list_claims() if c.field == "name")
    w.page.memory.set_policy(name, SharePolicy.LOCAL)
    client.generate_reply.reset_mock()
    w.compose("我叫什么名字？")
    w.submit()
    finish(w)
    check.assert_not_called()
    client.generate_reply.assert_not_called()


def test_running_turn_cannot_be_submitted_twice(ui):
    w, client = ui
    gate = Event()
    main_thread = get_ident()
    ids = []

    def slow(*args, **kwargs):
        ids.append(get_ident())
        gate.wait(2)
        return "收到"

    client.generate_reply.side_effect = slow
    w.compose("你好")
    w.submit()
    w.compose("下一条")
    w.submit()
    w.new_chat()
    assert not w.send.isEnabled() and w.pages.count() == 1
    gate.set()
    finish(w)
    assert len(ids) == 1 and ids[0] != main_thread
    assert w.editor.toPlainText() == "下一条" and w.send.isEnabled()


def test_shutdown_releases_a_pending_confirmation(ui):
    w, _ = ui
    w.page.memory.set_basic_profile("甲", "物理", 2)
    worker = TurnWorker(w.page.memory, "/profile delete", recall=False, extract=False)
    worker.approval.connect(lambda _: worker.stop())
    worker.start()
    for _ in range(200):
        QTest.qWait(10)
        if worker.isFinished():
            break
    if not worker.isFinished():
        worker.stop()
        worker.wait()
        pytest.fail("关闭窗口时未释放等待")
    assert w.page.memory.get_profile().name == "甲" and "取消" in worker.answer


def test_service_errors_never_expose_raw_exception(ui):
    w, client = ui
    client.generate_reply.side_effect = RuntimeError("敏感内容")
    w.compose("你好")
    w.submit()
    finish(w)
    assert w.page.memory.turn_count == 0
    assert not any("敏感内容" in entry for entry in w.page.records)
    assert w.editor.isEnabled()


@pytest.mark.parametrize("outcome", ["success", "temporary", "stop", "disconnect"])
def test_stream_visible_before_finish_and_only_complete_answer_is_archived(ui, outcome):
    w, client = ui
    if outcome == "temporary":
        w.new_chat(temporary=True)
    gate = Event()

    def stream(*args, on_delta, **kwargs):
        on_delta("我来查一下")
        on_delta("")
        on_delta("试试")
        on_delta("**复习**")
        gate.wait(3)
        if outcome == "disconnect":
            raise RuntimeError("断开")
        on_delta("。")
        return "试试**复习**。"

    client.generate_reply.side_effect = stream
    w.compose("推荐一种学习方法")
    w.submit()
    try:
        seen = []
        for _ in range(150):
            QTest.qWait(10)
            if w.page.live:
                seen.append(w.page.live.body.toPlainText())
            if seen and seen[-1] == "试试**复习**":
                break
        assert any(part and part != seen[-1] and seen[-1].startswith(part) for part in seen)
        assert w.worker and w.page.live.body.toPlainText() == "试试**复习**"
        assert w.stop.isVisible() and not w.page.live.copy_button.isEnabled()
        assert w.page.memory.turn_count == 0 and w.history.list_chats() == []
        if outcome == "stop":
            w.stop.click()
    finally:
        gate.set()
        finish(w)
    assert not w.stop.isVisible() and w.page.live is None
    rows = w.page.findChildren(RichAnswer)
    if outcome in ("success", "temporary"):
        assert [a.toPlainText() for a in rows] == ["试试复习。"]
        assert not rows[0].streaming
    if outcome == "temporary":
        client.request_extraction.assert_not_called()
        assert not w.history.list_chats()
    elif outcome == "success":
        turns, more = w.history.read(w.page.chat_id)
        assert not more and [t.answer for t in turns] == ["试试**复习**。"]
        assert w.page.memory.get_messages()[-1]["content"] == turns[0].answer
    else:
        assert not rows and not w.history.list_chats() and not w.page.memory.turn_count


@pytest.mark.parametrize("action", ["wait", "skip", "close"])
def test_one_large_delta_is_displayed_progressively_after_the_worker_exits(ui, action):
    w, client = ui
    text = "先复习线性回归，再用代码验证。\n" * 24 + "最后复盘。"

    def burst(*args, on_delta, **kwargs):
        on_delta("\n" + text)
        return text

    client.generate_reply.side_effect = burst
    w.compose("帮我安排今晚的复习")
    w.submit()
    samples = []
    for _ in range(200):
        QTest.qWait(10)
        if w.skip.isVisible() and w.page.live:
            partial = w.page.live.body.toPlainText()
            if partial and (not samples or partial != samples[-1]):
                samples.append(partial)
            if len(samples) >= 3:
                break
    assert len(samples) == 3
    assert all(text.startswith(s) and len(s) < len(text) for s in samples)
    assert samples[1].startswith(samples[0]) and samples[2].startswith(samples[1])
    assert w.worker.isFinished() and not w.stop.isVisible()
    assert not w.page.live.copy_button.isEnabled()
    if action == "skip":
        w.skip.click()
        assert not w.worker
    elif action == "close":
        assert w.close() and not w.worker
    else:
        finish(w)
    assert w.page.live is None and not w.page.flush_timer.isActive()
    assert [t.answer for t in w.history.read(w.page.chat_id)[0]] == [text]
    assert w.page.transcript().count(text) == 1 and client.generate_reply.call_count == 1


def test_final_reply_replaces_pending_unverified_text(ui):
    w, _ = ui
    w.page.add_text("问题", sender="我")
    w.page.receive("先看例子。错误的草稿")
    done = Mock()
    w.page.finish_answer("先看例子。核对后的结论", done)
    assert "错误" not in w.page.buffer
    w.page.show_all()
    assert "核对后的结论" in w.page.transcript() and "错误" not in w.page.transcript()
    done.assert_called_once()
    w.page.receive("还有内容在等待显示")
    w.page.receive("")
    assert not w.page.flush_timer.isActive() and not w.page.buffer and w.page.live is None


def test_paragraphs_keep_position_and_text_when_stream_finishes(ui):
    w, _ = ui
    w.page.add_text("段间距", sender="我")
    text = "第一段\n\n第二段\n\n第三段"
    w.page.receive(text)
    row = w.page.live
    for _ in range(100):
        QTest.qWait(10)
        if not w.page.flush_timer.isActive():
            break
    assert row.body.toPlainText() == text
    top, height = row.y(), row.body.height()
    w.page.finish_answer(text, Mock())
    QTest.qWait(50)
    assert row.text == text and not row.body.streaming
    assert row.y() == top and abs(row.body.height() - height) < row.body.fontMetrics().height()


def test_reopen_page_continue_clear_and_delete(ui, monkeypatch):
    w, client = ui
    ref = w.history.append(None, "问题0", "回答0")
    for i in range(1, 24):
        w.history.append(ref.id, f"问题{i}", f"回答{i}")
    other = w.history.append(None, "另一段", "无关内容")
    w.close()
    window = Window(w.sessions, "测试模型")
    window.show()
    try:
        assert window.chats.count() == 3 and not window.page.memory.turn_count
        assert not window.findChildren(RichAnswer)
        window.chats.setCurrentRow(2)
        assert window.page.chat_id == ref.id and window.page.memory.turn_count == 24
        assert len(window.page.findChildren(RichAnswer)) == 20
        window.page.older.click()
        assert window.page.older.isHidden() and len(window.page.findChildren(RichAnswer)) == 24
        assert not client.generate_reply.called and not client.request_extraction.called
        window.compose("继续讲")
        window.submit()
        finish(window)
        context = client.generate_reply.call_args.args[0]
        assert [m["content"] for m in context[1:]] == [
            x for i in range(24) for x in (f"问题{i}", f"回答{i}")
        ] + ["继续讲"]
        assert window.history.read(ref.id)[0][-1].question == "继续讲"
        assert window.history.list_chats() == [ref, other]
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Cancel)
        window.clear_chat()
        assert window.page.chat_id == ref.id
        monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
        window.clear_chat()
        assert window.page.chat_id is None and window.history.list_chats() == [other]
        window.chats.setCurrentRow(1)
        assert window.page.chat_id == other.id
        window.clear_chat(delete=True)
        assert not window.history.list_chats()
    finally:
        window.close()
        window.deleteLater()


def test_local_commands_and_temporary_chat_stay_out_of_history(ui):
    w, client = ui
    w.compose("/profile 离线测试 数学 1")
    w.submit()
    finish(w)
    assert not w.history.list_chats()
    w.new_chat(temporary=True)
    w.compose("临时提问")
    w.submit()
    finish(w)
    assert w.page.memory.turn_count == 1 and not w.history.list_chats()
    w.new_chat()
    w.compose("留在历史里")
    w.submit()
    finish(w)
    assert len(w.history.list_chats()) == 1
    assert w.history.list_chats()[0].title == "留在历史里"
    assert "临时提问" not in str(client.generate_reply.call_args.args)


def test_history_failure_preserves_reply_and_shows_warning(ui, monkeypatch):
    w, client = ui
    monkeypatch.setattr(w.history, "append", Mock(side_effect=LookupError("已删除")))
    w.compose("出一道题")
    w.submit()
    finish(w)
    assert w.page.memory.turn_count == 1 and not w.history.list_chats()
    assert "模拟回复" in w.page.findChild(RichAnswer).toPlainText()
    assert client.generate_reply.call_count == 1
    assert any("未能写入本机历史" in label.text() for label in w.page.findChildren(QLabel))


def test_mixed_reply_waits_for_consent_and_archives_only_final_text(ui, decision_json, monkeypatch):
    w, client = ui
    question = "我主修绘画，请推荐一本入门书。"
    raw = json.loads(decision_json(("我主修绘画", {"major": "绘画"})))
    client.request_extraction.return_value = LiveExtraction(**raw, intent="mixed")

    def stream(*args, on_delta, **kwargs):
        on_delta("我已经为你保存了专业。")
        return "我已经为你保存了专业。可以读《艺术的故事》。"

    client.generate_reply.side_effect = stream
    previews = []
    monkeypatch.setattr(dialogs, "confirm", lambda *_: False)
    original = w.receive

    def collect(text):
        previews.append(text)
        original(text)

    monkeypatch.setattr(w, "receive", collect)
    w.compose(question)
    w.submit()
    finish(w)
    assert previews == [] and w.page.memory.get_profile() is None
    final = w.page.memory.get_messages()[-1]["content"]
    assert "艺术的故事" in final and "已取消保存" in final and "已经为你保存" not in final
    assert [t.answer for t in w.history.read(w.page.chat_id)[0]] == [final]


def test_history_delete_failure_keeps_window_intact(ui, monkeypatch):
    w, _ = ui
    w.compose("图书馆")
    w.submit()
    finish(w)
    active = w.page
    monkeypatch.setattr(w.history, "delete", Mock(side_effect=SQLAlchemyError()))
    monkeypatch.setattr(QMessageBox, "warning", Mock())
    monkeypatch.setattr(QMessageBox, "question", lambda *_: QMessageBox.StandardButton.Yes)
    w.clear_chat(delete=True)
    assert w.page is active and w.page.memory.turn_count == 1
    assert w.history.read(active.chat_id)[0][0].question == "图书馆"


def test_stream_pins_bottom_unless_scrolled_up(ui):
    w, _ = ui
    w.page.add_text("测试", sender="我")
    w.page.receive("很长的回答。\n" * 100)
    bar = w.page.scroll.verticalScrollBar()
    for _ in range(100):
        QTest.qWait(10)
        if bar.maximum() > 0:
            break
    assert bar.value() == bar.maximum() > 0
    w.resize(850, 620)
    QTest.qWait(90)
    assert bar.value() == bar.maximum()
    bar.setValue(0)
    w.page.receive("新的内容。\n" * 10)
    QTest.qWait(100)
    assert bar.value() == 0


def test_memory_panel_source_correct_restrict_and_forget(ui, qt, monkeypatch, decision_json):
    from app.desktop.memory_panel import MemoryPanel
    from PySide6.QtWidgets import QPlainTextEdit

    w, client = ui
    monkeypatch.setattr(dialogs, "confirm", lambda *_: True)
    question = "我平时每段专注45分钟"
    raw = json.loads(decision_json((question, {"focus_minutes": 45})))
    client.request_extraction.return_value = LiveExtraction(**raw, intent="facts")
    w.compose(question)
    w.submit()
    finish(w)
    memory = w.page.memory
    assert memory.list_claims()[0].evidence[0].session_id == w.page.chat_id
    client.request_extraction.reset_mock()
    panel = MemoryPanel(w, memory)
    panel.show()
    seen = []

    def inspect_source():
        dialog = qt.activeModalWidget()
        seen.append(dialog.findChild(QPlainTextEdit).toPlainText())
        dialog.accept()

    QTimer.singleShot(10, inspect_source)
    panel.original.click()
    assert seen == [question]
    panel.policy.click()
    assert panel.claim.policy == "local" and memory.turn_count == 0

    def correct():
        dialog = qt.activeModalWidget()
        dialog.editor.setText("35")
        dialog.accept()

    QTimer.singleShot(10, correct)
    panel.edit.click()
    assert panel.claim.value == 35 and panel.claim.policy == "local"
    assert not panel.original.isEnabled() and panel.sources.count() == 2
    panel.sources.setCurrentIndex(1)
    assert panel.original.isEnabled()
    QTimer.singleShot(10, lambda: qt.activeModalWidget().reject())
    panel.forget.click()
    assert panel.table.rowCount() == 1
    QTimer.singleShot(10, lambda: qt.activeModalWidget().accept())
    panel.forget.click()
    assert not memory.list_claims() and panel.table.rowCount() == 0
    assert w.history.read(w.page.chat_id)[0][0].question == question
    client.request_extraction.assert_not_called()
    client.generate_reply.assert_not_called()
    panel.close()


def test_chat_crash_after_tool_save_keeps_receipt_without_chat(ui, monkeypatch):
    w, client = ui
    w.extract = False
    monkeypatch.setattr(dialogs, "confirm", lambda *_: True)

    def fail_after_save(messages, *, tools, on_delta):
        tools.execute("propose_profile_update", '{"name":"小北"}')
        raise TimeoutError("模拟请求中断")

    client.generate_reply.side_effect = fail_after_save
    w.compose("请记住我叫小北")
    w.submit()
    task = w.worker
    finish(w)
    assert task.failed and "已保存个人资料" in str(task.notices)
    assert not w.history.list_chats()
    (claim,) = w.page.memory.list_claims()
    assert claim.value == "小北" and claim.evidence[0].origin == "chat"
    assert claim.evidence[0].turn_id is None


def test_temporary_chat_does_not_run_extractor_or_update_via_commands(ui, monkeypatch):
    w, client = ui
    w.new_chat(temporary=True)
    prompt = Mock(return_value=True)
    monkeypatch.setattr(dialogs, "confirm", prompt)
    w.compose("请记住我叫某某")
    w.submit()
    finish(w)
    client.request_extraction.assert_not_called()
    tools = client.generate_reply.call_args.kwargs["tools"]
    assert tools.schemas() == []
    w.compose("/prefs 20:00 30 5")
    w.submit()
    finish(w)
    assert not w.page.memory.list_claims() and not w.history.list_chats()
    prompt.assert_not_called()


def test_main_topic_reopen_and_attach_independent_chat(ui, monkeypatch):
    from app.db.history import MAIN
    from PySide6.QtWidgets import QInputDialog

    w, client = ui
    assert w.page.memory.scope == MAIN and w.tasks_btn.isEnabled()
    w.compose("主聊天的专属问题")
    w.submit()
    finish(w)
    main_id = w.page.chat_id
    monkeypatch.setattr(QInputDialog, "getText", lambda *_: ("论文", True))
    w.create_topic()
    scope = w.page.memory.scope
    assert scope.topic_id and w.location.text() == "论文"
    w.compose("只在论文专题讨论的原文")
    w.submit()
    finish(w)
    topic_id = w.page.chat_id
    assert "主聊天的专属问题" not in str(client.generate_reply.call_args.args)
    w.new_chat()
    assert not w.tasks_btn.isEnabled()
    w.compose("这个对话稍后归入论文")
    w.submit()
    finish(w)
    w.assign_topic(scope.topic_id)
    assert w.page.memory.board and w.page.memory.scope == scope
    assert len([c for c in w.history.list_chats() if c.scope == scope]) == 2
    w.home_btn.click()
    assert w.page.chat_id == main_id
    w.close()
    window = Window(w.sessions, "测试模型")
    try:
        assert window.page.chat_id == main_id and window.page.memory.scope == MAIN
        window.compose("在主聊天接着说")
        window.submit()
        finish(window)
        context = str(client.generate_reply.call_args.args)
        assert "主聊天的专属问题" in context and "论文专题讨论的原文" not in context
        assert "稍后归入论文" not in context
        assert window.page.chat_id == main_id
        assert len(window.history.read(main_id)[0]) == 2
        assert len(window.history.read(topic_id)[0]) == 1
    finally:
        window.close()
        window.deleteLater()


def test_task_panel_update_history_finish_and_reopen(ui, qt):
    from app.db.history import ChatScope
    from app.desktop.task_panel import TaskPanel

    w, client = ui
    topic = w.history.create_topic("论文")
    w.topics[topic.id] = topic.name
    board = TaskPanel(w)
    board.show()

    def enter():
        dialog = qt.activeModalWidget()
        dialog.topic.setCurrentIndex(dialog.topic.findData(topic.id))
        dialog.title_edit.setText("实验报告")
        dialog.due.setText("2027-03-19")
        dialog.dependency.setText("等反馈")
        dialog.accept()

    QTimer.singleShot(10, enter)
    board.create.click()
    assert board.table.rowCount() == 1 and board.task.topic == "论文"
    board.close()
    w.new_chat(scope=ChatScope(topic_id=topic.id))
    board = TaskPanel(w)
    board.show()
    assert board.task.data.title == "实验报告" and board.history[0].version == 1

    def revise():
        dialog = qt.activeModalWidget()
        dialog.due.setText("2027-03-22 18:00")
        dialog.progress.setText("增强组已完成")
        dialog.status.setCurrentIndex(1)
        dialog.accept()

    QTimer.singleShot(10, revise)
    board.edit.click()
    assert board.history[0].version == 2 and board.task.data.status == "doing"
    assert "增强组已完成" in board.detail.toPlainText()
    board.versions.setCurrentIndex(1)
    assert "2027-03-19" in board.detail.toPlainText()
    assert not board.edit.isEnabled()
    board.versions.setCurrentIndex(0)
    QTimer.singleShot(10, lambda: qt.activeModalWidget().accept())
    board.complete.click()
    assert board.filter.currentText() == "已完成"
    assert board.task.data.status == "done" and board.task.version == 3
    board.close()
    w.home_btn.click()
    assert not w.page.memory.board.tasks()
    assert len(w.page.memory.board.tasks(include_closed=True)) == 1
    client.generate_reply.assert_not_called()
    client.request_extraction.assert_not_called()


def test_task_panel_relative_date_and_reversible_delete_confirm_once(ui, qt):
    from datetime import date

    from app.db.tasks import deadline
    from app.desktop.task_panel import TaskPanel

    w, client = ui
    panel = TaskPanel(w)
    panel.show()

    def create():
        dialog = qt.activeModalWidget()
        dialog.title_edit.setText("交实验报告")
        dialog.due.setText("周五")
        assert deadline("周五", date.today()) in dialog.due_preview.text()
        dialog.accept()

    QTimer.singleShot(15, create)
    panel.create.click()
    assert panel.task.data.due == deadline("周五", date.today())
    QTimer.singleShot(15, lambda: qt.activeModalWidget().reject())
    panel.remove.click()
    assert panel.task.active
    QTimer.singleShot(15, lambda: qt.activeModalWidget().accept())
    panel.remove.click()
    assert not panel.board.tasks()
    panel.filter.setCurrentIndex(2)
    assert panel.task.data.title == "交实验报告" and not panel.remove.isEnabled()
    client.generate_reply.assert_not_called()
    panel.close()


def test_topic_save_and_main_list_keep_separate_conversations(ui, monkeypatch):
    from app.db.history import ChatScope

    w, client = ui
    t = w.history.create_topic("论文")
    w.topics[t.id] = t.name
    w.new_chat(scope=ChatScope(topic_id=t.id))
    w.extract = False
    prompts = []
    monkeypatch.setattr(dialogs, "confirm", lambda _, p: prompts.append(p) or True)

    def generate(context, *, tools, on_delta):
        tools.execute(
            "save_task",
            json.dumps({"title": "一份保密报告", "due": "明天", "evidence": "明天交报告"}),
        )
        return "模型不应替换本机回执"

    client.generate_reply.side_effect = generate
    w.compose("请记住明天交报告，私下讨论不需要进任务")
    w.submit()
    finish(w)
    assert len(prompts) == 1 and "主聊天" in prompts[0] and "私下讨论" not in prompts[0]
    chat = w.page.chat_id
    assert chat and w.page.memory.turn_count == 1
    (task,) = w.page.memory.board.tasks()
    (turn,) = w.history.read(chat)[0]
    assert task.turn_id == turn.id and "本机已添加任务" in turn.answer
    assert turn.allow_context
    w.home_btn.click()
    w.compose("我有哪些任务？")
    w.submit()
    finish(w)
    assert client.generate_reply.call_count == 1
    main = w.page.chat_id
    answer = w.history.read(main)[0][-1].answer
    assert "一份保密报告" in answer and "私下讨论" not in answer
    client.generate_reply.side_effect = None
    w.compose("今天天气怎么样")
    w.submit()
    finish(w)
    assert client.generate_reply.call_args.args[0][-2]["content"] == answer
    assert "私下讨论" not in str(client.generate_reply.call_args.args)


def test_desktop_portrait_link_edit_and_scope(ui):
    from app.desktop.portrait_panel import PortraitEditor, PortraitPanel

    w, client = ui
    for i, msg in enumerate(["先给代码，再解释原理", "帮我实现这个类，然后讲讲代码"]):
        client.request_extraction.return_value = LiveExtraction(
            intent="none",
            candidates=[],
            decisions={},
            portrait={
                "scene": "coding",
                "signals": [
                    {
                        "subject": "self",
                        "basis": "request",
                        "evidence": msg,
                        "category": "preference",
                        "value": "code_first",
                        "repeatable": True,
                    }
                ],
            },
        )
        w.compose(msg)
        w.submit()
        finish(w)
        store = w.page.memory.portrait
        # 推进一次真实的后台工作周期，不在 GUI 线程里等待默认的 30 秒。
        w.organizer.last = 0
        w.organizer.tick()
        w.organizer.task.result(timeout=5)
        (entry,) = store.entries()
        evidence, session_id = store.sources(entry)[0]
        assert session_id == w.page.chat_id
        assert store.original(entry, evidence.interaction_id) == msg
        assert entry.basis == ("inferred" if i else "pending")
    assert not w.count.text()
    topic = w.history.create_topic("软件实践")
    panel = PortraitPanel(w, store)
    assert panel.sources.count() == 2 and panel.original.isEnabled()
    editor = PortraitEditor(panel, panel.entry)
    editor.scope.setCurrentIndex(editor.scope.findData(topic.id))
    editor.style_choice.setCurrentIndex(editor.style_choice.findData("explain_first"))
    editor.local.setChecked(True)
    editor.accept()
    panel.reload()
    assert panel.entry.local_only and panel.entry.scope == topic.id
    assert panel.entry.value == "explain_first" and not panel.original.isEnabled()
    panel.filter.setCurrentIndex(panel.filter.findData("goal"))
    assert panel.table.rowCount() == 0 and not panel.forget.isEnabled()
    assert not w.page.memory.get_messages()
    panel.close()


def test_desktop_unarchived_observations_never_learn(ui, monkeypatch):
    w, client = ui
    msg = "以后都先讲思路再写代码"
    client.request_extraction.return_value = LiveExtraction(
        intent="none",
        candidates=[],
        decisions={},
        portrait={
            "scene": "coding",
            "signals": [
                {
                    "subject": "self",
                    "basis": "explicit",
                    "evidence": msg,
                    "category": "preference",
                    "value": "explain_first",
                }
            ],
        },
    )
    monkeypatch.setattr(w.history, "append", Mock(side_effect=LookupError))
    w.compose(msg)
    w.submit()
    finish(w)
    assert not w.page.memory.portrait.entries() and w.page.memory.pending_learning is None


def test_title_search_preserves_drafts_and_does_not_load_bodies(ui):
    w, client = ui
    w.compose("主聊天草稿")
    w.new_chat()
    w.compose("图书馆自习座位")
    w.submit()
    finish(w)
    w.open_main()
    assert w.editor.toPlainText() == "主聊天草稿"
    w.search_history()
    w.search.setText("模拟回复")
    assert w.no_history.isVisible()
    w.search.setText("座位")
    assert not w.no_history.isVisible() and w.chats.item(0).isHidden()
    QTest.keyClick(w.search, Qt.Key.Key_Return)
    assert w.page.chat_id and not w.search.isVisible()
    w.open_main()
    w.search_history()
    QTest.keyClick(w.search, Qt.Key.Key_Escape)
    assert w.editor.toPlainText() == "主聊天草稿" and not w.search.isVisible()
    assert client.generate_reply.call_count == 1


def test_starters_follow_mode_and_dock_moves_after_sending(ui):
    w, client = ui
    w.resize(842, 606)
    QTest.qWait(15)
    top = w.box.mapTo(w, w.box.rect().topLeft()).y()
    w.local = True
    w.refresh()
    w.findChildren(Suggestion)[0].click()
    assert w.editor.toPlainText() == "/profile"
    w.local = False
    w.refresh()
    w.compose("草稿\n" * 9)
    QTest.qWait(20)
    assert 80 < w.editor.height() < 175
    w.compose("帮我想个主题")
    w.submit()
    finish(w)
    QTest.qWait(15)
    assert not w.starters.isVisible()
    assert w.box.mapTo(w, w.box.rect().topLeft()).y() > top
    assert client.generate_reply.call_count == 1


def test_timeline_for_streamed_and_restored_reply_preserves_original(ui, qt):
    from app.desktop.schedule import ScheduleCard
    from app.desktop.widgets import ReplyRow
    from PySide6.QtWidgets import QPlainTextEdit

    w, client = ui
    text = (
        "可以分三步。\n\n### 复习计划\n\n"
        "1. **9:00 – 09:35** 复习定义\n2. **09:35 – 09:45** 休息\n"
        "3. **09:45 – 10:20** 做练习\n\n最后对照答案。"
    )

    def reply(*_, on_delta, **kwargs):
        on_delta(text[:19])
        on_delta(text[19:])
        return text

    client.generate_reply.side_effect = reply
    w.compose("安排上午的复习")
    w.submit()
    finish(w)
    card = w.page.findChild(ScheduleCard)
    assert card and any(label.text() == "共 80 分钟" for label in card.findChildren(QLabel))
    row = w.page.findChild(ReplyRow)
    assert row.text == text == w.history.read(w.page.chat_id)[0][-1].answer
    w.compose("不要覆盖已有草稿")
    row.reuse()
    assert w.editor.toPlainText() == "不要覆盖已有草稿\n安排上午的复习"
    assert client.generate_reply.call_count == 1
    row.mark.click()
    assert row.mark.isChecked()
    seen = []

    def check_preview():
        dialog = qt.activeModalWidget()
        seen.append(dialog.findChild(QPlainTextEdit).toPlainText())
        dialog.reject()

    QTimer.singleShot(25, check_preview)
    w.share_btn.click()
    assert text in seen[0] and "不要覆盖" not in seen[0]
    reopened = Window(w.sessions, "另一模型")
    try:
        reopened.show()
        QTest.qWait(30)
        assert reopened.page.findChild(ScheduleCard)
        assert reopened.page.findChild(ReplyRow).text == text
        assert not reopened.page.findChild(ReplyRow).mark.isChecked()
    finally:
        reopened.close()


def test_schedule_parser_handles_tables_and_falls_back_for_ambiguous_input():
    from app.desktop.schedule import parse_schedule

    table = "| 时段 | 活动 |\n|:---|---|\n|18:00 - 18:25|复习【基础】|\n|18:25~18:35|休息|"
    plan = parse_schedule(table)
    assert [x.minutes for x in plan.slots] == [25, 10]
    assert plan.slots[0].tag == "基础"
    assert parse_schedule(table.replace("18:25~", "18:15~")) is None
    assert parse_schedule("~~~\n" + table + "\n~~~") is None
    assert parse_schedule("只聊 10:00 到 12:00。") is None
    assert parse_schedule(table.replace("18:35", "26:00")) is None
    assert parse_schedule(table.replace("时段", "费用")) is None


def test_text_file_only_enters_draft(ui, tmp_path, monkeypatch):
    from PySide6.QtWidgets import QFileDialog

    w, client = ui
    path = tmp_path / "课堂笔记.md"
    path.write_text("# 向量\n课堂笔记", encoding="utf-8")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *_: (str(path), ""))
    w.compose("帮我总结一下")
    w.attachment.click()
    assert "课堂笔记.md" in w.editor.toPlainText()
    assert w.editor.toPlainText().startswith("帮我总结一下")
    assert str(tmp_path) not in w.editor.toPlainText()
    assert not w.history.list_chats()
    client.generate_reply.assert_not_called()
    client.request_extraction.assert_not_called()


def propose_todos(w, client, items=None, *, question=None, reopen=False):
    from app.desktop.task_card import TaskCard
    from app.tool_calling import run_with_tools

    question = question or "帮我添加两条待办，周四提交材料，周三下午三点组会报告。"
    name = "reopen_task_draft" if reopen else "propose_tasks"
    tasks = items or [
        {"title": "提交材料", "due": "周四", "priority": "high"},
        {"title": "组会报告", "due": "周三 15:00"},
    ]

    def generate(context, *, tools, on_delta):
        def request(messages, tool_choice):
            assert tools.is_available(name) and tool_choice == "auto"
            return {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "add",
                        "type": "function",
                        "function": {
                            "name": name,
                            "arguments": json.dumps({} if reopen else {"tasks": tasks}),
                        },
                    }
                ],
            }

        return run_with_tools(context, request, tools=tools)

    client.generate_reply.side_effect = generate
    w.compose(question)
    w.submit()
    for _ in range(200):
        QTest.qWait(10)
        card = w.page.findChild(TaskCard)
        if card and card.isVisible():
            return card
    pytest.fail("没有显示确认卡片")


def test_mistaken_cancel_reopens_exact_card_without_writing_or_sharing_edits(ui, qt):
    w, client = ui
    client.generate_reply.return_value = (
        "组会报告、提交材料和奖学金申请，要我把这三件事记成待办吗？"
    )
    w.compose("帮我把手上的事情按时间排一下")
    w.submit()
    finish(w)
    items = [
        {"title": "组会报告", "due": "2026-12-23 15:00"},
        {"title": "提交材料", "due": "2026-12-24"},
        {"title": "奖学金申请", "due": "2026-12-25"},
    ]
    card = propose_todos(w, client, items, question="记吧")
    assert "奖学金申请" in str(client.generate_reply.call_args.args)
    one, two, three = card.rows
    one.check.click()
    two.pencil.click()
    two.title.setText("本机手改过的标题")
    two.level.menu().actions()[0].trigger()
    QTimer.singleShot(15, lambda: qt.activeModalWidget().clear_due())
    three.date_button.click()
    card.cancel.click()
    finish(w)
    memory = w.page.memory
    assert not memory.board.tasks() and memory.paused_tasks
    assert "本机手改过的标题" not in str(w.history.read(w.page.chat_id))
    reopened = propose_todos(w, client, question="点错了，记吧", reopen=True)
    assert "本机手改过的标题" not in str(client.generate_reply.call_args.args)
    assert "本机手改过的标题" not in str(w.page.records)
    assert not memory.board.tasks() and "2" in reopened.confirm.text()
    one, two, three = reopened.rows
    assert not one.check.isChecked() and not one.date_button.isEnabled()
    assert one.due == "2026-12-23 15:00" and three.due is None
    assert two.title.text() == "本机手改过的标题" and two.priority == "high"
    reopened.confirm.click()
    finish(w)
    assert memory.paused_tasks is None
    saved = memory.board.tasks()
    assert [t.data.title for t in saved] == ["本机手改过的标题", "奖学金申请"]
    assert saved[0].data.priority == "high" and saved[1].data.due is None
    assert client.generate_reply.call_count == 3


def test_task_card_edit_select_and_commit_once(ui, qt, monkeypatch):
    from app.desktop.task_panel import TaskPanel
    from PySide6.QtCore import QDate, QTime

    w, client = ui
    monkeypatch.setattr(dialogs, "confirm", lambda *a: pytest.fail("卡片无需二次弹窗"))
    w.resize(842, 640)
    card = propose_todos(w, client)
    QTest.qWait(40)
    assert not w.page.memory.board.tasks() and not w.page.chat_id
    assert "2" in card.confirm.text() and card.confirm.isEnabled()
    assert not w.page.scroll.horizontalScrollBar().maximum()
    one, two = card.rows
    assert "全天" in one.date_button.text() and "15:00" in two.date_button.text()
    one.check.click()
    assert "1" in card.confirm.text() and not one.date_button.isEnabled()
    two.check.click()
    assert not card.confirm.isEnabled()
    two.check.click()
    two.pencil.click()
    assert not two.title.isReadOnly()
    two.title.setText("新的报告")
    two.pencil.click()
    two.level.menu().actions()[2].trigger()
    assert two.priority == "low"

    def edit_time():
        editor = qt.activeModalWidget()
        editor.day.setDate(QDate(2027, 3, 9))
        editor.all_day.setChecked(False)
        editor.time.setTime(QTime(14, 5))
        editor.apply_due()

    QTimer.singleShot(15, edit_time)
    two.date_button.click()
    assert two.due == "2027-03-09 14:05" and "14:05" in two.date_button.text()
    card.confirm.click()
    card.submit(True)
    finish(w)
    assert client.generate_reply.call_count == 1
    (saved,) = w.page.memory.board.tasks()
    assert (
        saved.data.title == "新的报告"
        and saved.data.due == "2027-03-09 14:05"
        and saved.data.priority == "low"
    )
    (turn,) = w.history.read(w.page.chat_id)[0]
    assert turn.id == saved.turn_id and turn.allow_context
    assert w.page.memory.get_messages()[-1]["content"] == turn.answer
    assert "新的报告" in turn.answer and "提交材料" not in turn.answer
    assert "新的报告" not in str(w.page.records)
    panel = TaskPanel(w)
    assert panel.table.item(0, 3).text() == "低优先级"
    panel.close()


def test_task_card_edit_validation_and_cancel(ui, qt):
    from app.db.tasks import TaskDraft

    w, client = ui
    w.page.memory.board.save(TaskDraft(title="提交材料"))
    card = propose_todos(w, client)
    assert not card.confirm.isEnabled() and card.error.isVisible()
    card.edit.click()
    one, two = card.rows
    assert not one.title.isReadOnly() and not two.title.isReadOnly()
    one.title.setText("")
    assert not card.confirm.isEnabled()
    one.title.setText(two.title.text())
    assert not card.confirm.isEnabled()
    one.title.setText("其他任务")
    assert card.confirm.isEnabled()
    card.edit.click()
    QTimer.singleShot(15, lambda: qt.activeModalWidget().clear_due())
    two.date_button.click()
    assert two.due is None and "未设日期" in two.date_button.text()
    card.cancel.click()
    finish(w)
    assert len(w.page.memory.board.tasks()) == 1 and not w.page.memory.focus
    assert "暂未添加" in w.history.read(w.page.chat_id)[0][0].answer


def test_task_card_close_while_pending_does_not_write(ui):
    w, client = ui
    propose_todos(w, client)
    board = w.page.memory.board
    w.close()
    finish(w)
    assert not board.tasks() and not w.isVisible()


def test_core_memory_panel_and_persistent_settings(ui):
    from app.desktop.long_term import LongTermPanel
    from app.desktop.memory_panel import MemoryPanel
    from app.memory import MemoryManager

    window, _ = ui
    memory = window.page.memory
    memory.portrait.edit(scene="general", category="interest", value="手工装帧", local_only=False)
    memory.portrait.edit(scene="general", category="interest", value="本机记录", local_only=True)
    panel = MemoryPanel(window, memory)
    dialog = LongTermPanel(panel, memory)
    assert dialog.table.rowCount() == 1
    dialog.table.item(0, 0).setCheckState(Qt.CheckState.Checked)
    dialog.background.setChecked(False)
    dialog.interval.setValue(60)
    dialog.accept()
    panel.refresh()
    store = MemoryManager(window.sessions).long_term
    assert not store.options().background and store.options().interval == 60
    assert [i.value for i in store.list() if i.access == "core"] == ["手工装帧"]
    dialog.deleteLater()
    panel.deleteLater()
