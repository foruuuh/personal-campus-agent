"""检验跨日后的真实请求内容，不用模拟模型的回复充当断言。"""

from datetime import UTC, date, datetime, timedelta

import pytest
from app import conversation
from app.db.history import MAIN, History
from app.db.models import ChatTurn
from app.db.tasks import TaskDraft
from app.memory import MemoryManager, short_term
from app.task_tools import task_list

from .test_notice_flow import step
from .test_scenarios import results


@pytest.mark.parametrize("restart", [False, True])
def test_yesterday_is_not_today_after_midnight(memory, api, monkeypatch, restart):
    yesterday = date(2026, 12, 23)
    today = yesterday + timedelta(days=1)

    class Clock(date):
        current = yesterday

        @classmethod
        def today(cls):
            return cls.current

    monkeypatch.setattr(conversation, "date", Clock)
    monkeypatch.setattr(short_term, "date", Clock)
    sessions = memory.board.sessions
    personal = MemoryManager(sessions, scope=MAIN, personal_mode=True)
    for name, due in (
        ("开组会", "2026-12-23"),
        ("组会报告", "2026-12-23 15:00"),
        ("交材料", "2026-12-24 20:30"),
        ("读论文", "2026-12-25"),
    ):
        personal.board.save(TaskDraft(title=name, due=due))
    agent = conversation.create_agent(
        personal, confirm=pytest.fail, notify=pytest.fail, auto_extract=False
    )
    question = "查看一下待办"
    old = "今天 12/23 开组会、组会报告，明天交材料，周五读论文。"
    api.responses.extend([step("list_tasks"), {"content": old}])
    agent.chat(question)
    before = results(api.requests[-1])["list_tasks"]
    assert before["today"] == "2026-12-23"
    assert not any(row["overdue"] for row in before["tasks"])
    if restart:
        saved = History(sessions).append(
            None,
            question,
            old,
            scope=MAIN,
            last_query=personal.query_snapshot(personal.context_epoch()),
        )
        with sessions.begin() as db:
            db.get(ChatTurn, saved.turn_id).created_at = (
                datetime(2026, 12, 23, 0, 10).astimezone(UTC).replace(tzinfo=None)
            )
        personal.resume_chat(saved.id)

    Clock.current = today
    api.responses.extend([step("list_tasks", mode="shown"), {"content": "已重新查过。"}])
    agent.chat(question)
    messages = api.requests[-2]["messages"]
    assert "今天是2026-12-24，星期四" in messages[0]["content"]
    assert "历史问答 · 2026-12-23" in messages[-3]["content"]
    assert messages[-2]["content"] == old and messages[-1]["content"] == question
    assert personal.get_messages()[0]["content"] == question
    after = results(api.requests[-1])["list_tasks"]
    assert after["today"] == "2026-12-24"
    rows = {t["title"]: t for t in after["tasks"]}
    assert rows["开组会"]["due_label"] == "昨天 2026-12-23 · 已逾期"
    assert rows["组会报告"]["due_label"] == "昨天 2026-12-23 15:00 · 已逾期"
    assert rows["交材料"]["due_label"] == "今天 2026-12-24 20:30"
    assert rows["读论文"]["due_label"] == "明天 2026-12-25"
    assert {name for name, t in rows.items() if t["overdue"]} == {"开组会", "组会报告"}
    assert [t["due"] for t in before["tasks"]] == [t["due"] for t in after["tasks"]]
    digest = short_term.summarize(short_term.Digest([]), personal.context.history[:1])
    assert all("2026-12-23" in note[1] for note in digest.notes)


def test_local_list_and_overdue_filter_agree_across_years(memory):
    board = memory.board
    today = date(2027, 1, 1)
    board.save(TaskDraft(title="旧事项", due="2026-12-31"))
    board.save(TaskDraft(title="已交", due="2026-12-31", status="done"))
    board.save(TaskDraft(title="已撤销", due="2026-12-31", status="cancelled"))
    board.save(TaskDraft(title="未排期"))
    board.save(TaskDraft(title="新事项", due="2027-01-01"))
    text = task_list(board, today, "含已完成")
    assert text.count("已逾期") == 1
    assert "昨天 2026-12-31 · 已逾期" in text and "今天 2027-01-01" in text
    overdue = task_list(board, today, "逾期")
    assert "旧事项" in overdue and "1 项" in overdue


def test_rescheduled_deadline_does_not_mark_old_versions_overdue(memory, chat, confirm):
    today = date.today()
    first = memory.board.save(TaskDraft(title="报告", due=str(today - timedelta(days=1))))
    memory.board.save(TaskDraft(title="报告", due=str(today)), previous=first)
    confirm.side_effect = [True, True]
    _, requests = chat(
        "查一下报告改期前后的截止时间",
        step("list_tasks"),
        step("task_history", task_id=first.id),
        {"content": "改到今天。"},
    )
    tools = results(requests[-1])
    current, old = tools["task_history"]["tasks"]
    assert current == tools["list_tasks"]["tasks"][0] and not current["overdue"]
    assert old["due"] == first.data.due and "overdue" not in old and "due_label" not in old
