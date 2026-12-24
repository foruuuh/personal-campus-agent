"""所有记忆回放都离线，真实 HTTP 和用户数据库不应参与。"""

import socket
from datetime import date

import pytest
from app import conversation
from app.core.budget import ContextBudget


def pytest_addoption(parser):
    parser.addoption(
        "--memory-report", action="store_true", help="将离线记忆评测写入 test-reports/"
    )


class ReplayDate(date):
    @classmethod
    def today(cls):
        return date(2026, 12, 24)


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    def deny(*args, **kwargs):
        pytest.fail("记忆评测不能访问网络")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "getaddrinfo", deny)
    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "isolated.db"))
    monkeypatch.setitem(ContextBudget.model_config, "env_file", None)
    monkeypatch.setenv("CONTEXT_TOKENS", "32768")
    monkeypatch.setenv("REPLY_TOKENS", "2048")
    monkeypatch.setattr(conversation, "date", ReplayDate)
