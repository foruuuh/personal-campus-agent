"""短对话用临时 SQLite 和虚构数据。模型响应走内存 HTTP。"""

import socket
from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.campus.szu import NoticeDetail, NoticePreview
from app.conversation import create_agent
from app.db.database import open_database
from app.db.history import MAIN
from app.memory import MemoryManager

from . import BODY, LECTURE


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def block(*args, **kwargs):
        pytest.fail("基线回放禁止联网")

    monkeypatch.setattr(socket.socket, "connect", block)
    monkeypatch.setattr(socket.socket, "connect_ex", block)


@pytest.fixture
def memory(tmp_path):
    with open_database(tmp_path / "baseline.db") as sessions:
        yield MemoryManager(sessions, scope=MAIN)


@pytest.fixture
def notices(memory):
    today = date.today()
    items = [
        NoticePreview(
            notice_id=str(i),
            title=title,
            category="学术讲座",
            listed_on=today - timedelta(days=days),
        )
        for i, title, days in [
            (1, LECTURE, 1),
            (2, "AI 论坛", 0),
            (3, "奖学金申请", 1),
            (4, "往年奖学金", 10),
        ]
    ]
    inbox = memory.inbox
    inbox.sync(
        SimpleNamespace(
            get_latest=lambda **kw: items,
            get_notices=lambda name: [i for i in items if i.category == name],
        )
    )
    inbox.read_notice(
        1, client=SimpleNamespace(get_detail=lambda _: NoticeDetail(notice_id="1", body=BODY))
    )
    inbox.mark_read(1, read=False)
    return inbox


@pytest.fixture
def confirm():
    return Mock(side_effect=pytest.fail)


@pytest.fixture
def chat(memory, api, confirm):
    agent = create_agent(memory, confirm=confirm, notify=pytest.fail, auto_extract=False)

    def ask(question, *responses):
        start = len(api.requests)
        api.responses.extend(responses)
        reply = agent.chat(question)
        assert not api.responses, "模型未收到预期的后续请求"
        return reply, api.requests[start:]

    return ask
