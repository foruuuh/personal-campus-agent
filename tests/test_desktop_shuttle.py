"""主窗口导航、提醒生命周期和后台工具。地图、模型和校方数据均离线替身。"""

import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6")
pytest.importorskip("qtawesome")

from PySide6.QtCore import Signal
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from app.campus.szu.shuttle import ShuttleWatch
from app.campus.szu.shuttle.route import CCW, Bus, Circuit, Point, ShuttleError, Snapshot, Stop
from app.db.database import open_database
from app.desktop import dialogs, shuttle_panel
from app.desktop.window import Window


class Map(QWidget):
    loadFinished = Signal(bool)
    paused = False
    loads = 0

    def refresh(self):
        self.loads += 1
        self.loadFinished.emit(True)

    def pause(self):
        self.paused = True

    def resume(self):
        self.paused = False

    def stop(self):
        self.paused = True


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def ui(app, monkeypatch, tmp_path):
    monkeypatch.setattr(shuttle_panel, "_map", Map)
    path = [
        Point(lng=x / 111195, lat=y / 111195)
        for x, y in ((0, 0), (500, 0), (500, 500), (0, 500), (0, 0))
    ]
    stops = [
        Stop(id=str(i), name=n, campusId="yuehai", **path[i].model_dump())
        for i, n in enumerate(["北门", "汇星楼", "西门"])
    ]
    route = Circuit("yuehai", "loop", "环线", path, stops)
    with open_database(tmp_path / "mock.db") as sessions:
        w = Window(sessions, "测试模型")
        w.native_alert = Mock()
        s = w.shuttle
        s.now = 1800000000.0
        s.service = Mock()
        s.service.clock = lambda: s.now
        s.service.route.return_value = route
        s.service.snapshot.side_effect = lambda _: Snapshot(
            route,
            (Bus("id", "9号车", Point(lat=160 / 111195, lng=0), s.now, CCW, True),),
            s.now,
            s.now,
        )
        s.watch = ShuttleWatch(s.service.clock)
        w.show()
        QTest.qWait(10)
        try:
            yield w, s
        finally:
            w.close()
            if w.worker:
                w.worker.wait(2000)
            QTest.qWait(20)
            w.deleteLater()


def ready(s):
    for _ in range(120):
        QTest.qWait(10)
        s.tick()
        if not s.route_job and not s.poll_job:
            return
    pytest.fail("小巴后台任务未结束")


def test_embedded_map_and_navigation_keep_draft(ui):
    w, s = ui
    assert s.web is None and s.isHidden()
    w.compose("我的聊天草稿")
    w.shuttle_btn.click()
    assert s.web.isVisible() and not w.content.isVisible()
    assert w.shuttle_btn.property("active") and not w.home_btn.property("active")
    assert w.notice_btn.y() < w.shuttle_btn.y() < w.tasks_btn.y()
    assert s.web.loads == 1
    s.web.loadFinished.emit(False)
    assert s.loading.isVisible()
    s.reload_btn.click()
    assert s.web.loads == 2 and s.web.isVisible()
    back = next(b for b in s.findChildren(QPushButton) if b.text().strip() == "返回聊天")
    back.click()
    assert s.web.paused and w.content.isVisible()
    w.shuttle_btn.click()
    assert not s.web.paused and s.web.loads == 2
    w.notice_btn.click()
    assert s.isHidden() and w.notices.isVisible()
    w.shuttle_btn.click()
    assert w.notices.isHidden()
    w.home_btn.click()
    assert w.editor.toPlainText() == "我的聊天草稿"
    s.service.snapshot.assert_not_called()


def test_sidebar_one_shot_survives_switch_and_opens_from_banner(ui):
    w, s = ui
    w.shuttle_btn.click()
    s.remind.click()
    ready(s)
    assert s.form.isVisible() and not s.submit.isEnabled()
    s.origin.setCurrentIndex(1)
    s.destination.setCurrentIndex(2)
    assert "逆时针" in s.preview.text()
    s.submit.click()
    assert s.watch.active and w.shuttle_badge.isVisible()
    w.home_btn.click()
    ready(s)
    assert w.content.isVisible() and w.shuttle_alert.isVisible()
    assert "9号车" in w.shuttle_alert.text() and "北门" in s.feedback.text()
    assert s.watch.active is None and not w.shuttle_badge.isVisible()
    w.shuttle_alert.click()
    assert s.web.isVisible() and w.shuttle_alert.isHidden()
    s.now += 60
    ready(s)
    s.service.snapshot.assert_called_once()
    w.native_alert.assert_called_once()


def test_retry_and_cancel_before_late_position(ui):
    w, s = ui
    w.shuttle_btn.click()
    s.service.snapshot.side_effect = ShuttleError("断网")
    s.watch.change(None, s.service.route("yuehai").trip("北门"))
    ready(s)
    assert "自动重试" in s.feedback.text()
    assert s.watch.active and not w.shuttle_alert.isVisible()
    s.now += 7
    ready(s)
    s.service.snapshot.assert_called_once()
    s.now += 6
    s.tick()
    s.remind.click()
    ready(s)
    assert not s.watch.active and "已取消" in s.feedback.text()
    assert s.service.snapshot.call_count == 2
    w.native_alert.assert_not_called()


def test_chat_watch_and_sidebar_share_state(ui, monkeypatch):
    w, s = ui
    w.extract = w.recall = False
    prompt = Mock(return_value=True)
    monkeypatch.setattr(dialogs, "confirm", prompt)

    def generate(messages, *, tools, on_delta):
        result = tools.execute("watch_shuttle", '{"campus":"粤海","origin":"北门","meters":100}')
        assert result.status == "watching"
        return "已在北门开启提醒。"

    monkeypatch.setitem(sys.modules, "app.llm.client", SimpleNamespace(generate_reply=generate))
    w.compose("粤海北门的小巴到站前100米提醒我")
    w.submit()
    for _ in range(250):
        QTest.qWait(10)
        if not w.worker:
            break
    assert not w.worker
    ready(s)
    prompt.assert_called_once()
    assert s.watch.active.meters == 100
    assert w.shuttle_badge.isVisible() and s.web is None
    w.shuttle_btn.click()
    s.remind.click()
    assert not s.watch.active and not w.shuttle_badge.isVisible()
    w.native_alert.assert_not_called()
