"""真实 SQLite、离线模型回放。公文列表使用原查询的连续序号。"""

import re
from datetime import date
from types import SimpleNamespace

import pytest
from app.campus.szu import NoticeDetail, NoticePreview
from app.campus.szu.query import NoticeQuery, search
from app.db.history import MAIN, History
from app.db.tasks import TaskDraft
from app.memory import MemoryManager
from app.working_memory import NoticeFilters, NoticeFocus, PausedTasks

from .test_notice_flow import DETAIL, MARK, step
from .test_scenarios import SEARCH, results


def seed(inbox, count=16):
    items = [
        NoticePreview(
            notice_id=str(count + 1 - i),
            title=f"虚构课程 {i:02}",
            listed_on=date.today(),
            category="学术讲座",
        )
        for i in range(1, count + 1)
    ]
    items.append(NoticePreview(notice_id="8888", title="无关公文", category="校园生活"))
    inbox.sync(
        SimpleNamespace(
            get_latest=lambda **kw: items,
            get_notices=lambda category: [i for i in items if i.category == category],
        ),
        force=True,
    )


def numbers(text):
    return [int(n) for n in re.findall(r"(?m)^([0-9]+)\. 虚构课程", text)]


def test_next_eleven_after_clarification_and_draft(memory, chat, confirm):
    seed(memory.inbox)
    memory.sync_context()
    draft = PausedTasks((TaskDraft(title="私下的材料"),))
    memory.pending_action = draft
    answer, requests = chat("前五条讲座", step(SEARCH, category="讲座"), {"content": "先看这几条"})
    assert numbers(answer) == [1, 2, 3, 4, 5]
    info = results(requests[-1])[SEARCH]
    assert info["matched"] == 16 and info["remaining"] == 11 and info["next_offset"] == 5
    _, requests = chat("看后面的", {"content": "你是想看后面全部吗？"})
    messages = requests[0]["messages"]
    assert "后面还有 11 条" in messages[-2]["content"]
    assert "取消的待办预览" not in str(messages) and "私下的材料" not in str(messages)
    answer, requests = chat(
        "我说看后面11条没展开的、",
        step(SEARCH, mode="next", limit=11),
        {"content": "这是后续结果。"},
    )
    assert numbers(answer) == list(range(6, 17))
    assert "无关公文" not in answer and "虚构课程" not in str(requests)
    info = results(requests[-1])[SEARCH]
    assert info["shown"] == 11 and info["remaining"] == 0 and not info["has_more"]
    assert memory.pending_action is draft and not confirm.called
    answer, _ = chat("还有吗", step(SEARCH, mode="next"), {"content": "到末尾了。"})
    assert "没有更多" in answer and numbers(answer) == []
    answer, _ = chat("再看这页", step(SEARCH, mode="shown"), {"content": "重新展示。"})
    assert numbers(answer) == list(range(6, 17))


def test_position_outside_first_page_and_global_numbering(memory, chat, confirm):
    inbox = memory.inbox
    seed(inbox)
    detail = NoticeDetail(notice_id="6", body="第十一项的私有正文")
    inbox.read_notice("6", client=SimpleNamespace(get_detail=lambda key: detail), mark_read=False)
    confirm.side_effect = [True, True]
    chat("看前五条", step(SEARCH, category="讲座"), {"content": "已列出"})
    _, calls = chat("第11条说什么", step(DETAIL, position=11), {"content": "解读"})
    assert results(calls[-1])[DETAIL]["body"] == detail.body
    assert memory.focus.selected == 11 and memory.focus.cursor == 5
    assert inbox.unread_count() == 17
    answer, calls = chat("全部剩下的", step(SEARCH, mode="remaining"), {"content": "列出"})
    assert numbers(answer) == list(range(6, 17))
    assert detail.body not in str(calls) and not memory.focus.selected
    answer, _ = chat("把第11条标已读", step(MARK, position=11, read=True))
    assert "虚构课程 11" in answer and confirm.call_count == 2
    assert inbox.list_notices(notice_ids=("6",))[0].is_read
    answer, _ = chat("第1条", step(SEARCH, position=1), {"content": "展示"})
    assert numbers(answer) == [1]
    answer, _ = chat("第11条", step(SEARCH, position=11), {"content": "展示"})
    assert numbers(answer) == [11] and detail.body in answer


def test_order_frozen_across_sync_archive_and_read_change(memory, chat):
    inbox = memory.inbox
    seed(inbox)
    chat("看未读", step(SEARCH, category="讲座", unread_only=True), {"content": "列举"})
    epoch = memory.context_epoch()
    snapshot = memory.query_snapshot(epoch)
    assert "虚构课程" not in snapshot
    saved = History(inbox.sessions).append(
        None, "问题", "答复", scope=MAIN, last_query=snapshot, allow_context=False, epoch=epoch
    )
    restored = MemoryManager(inbox.sessions, scope=MAIN)
    restored.resume_chat(saved.id)
    assert restored.focus == memory.focus
    inbox.mark_read("16")
    inbox.mark_read("10")
    inserted = NoticePreview(
        notice_id="55", title="后来新增", category="学术讲座", listed_on=date.today()
    )
    inbox.sync(SimpleNamespace(get_latest=lambda **kw: [inserted], get_notices=lambda _: []))
    result = search(
        inbox, NoticeQuery(mode="next", limit=11), date.today(), previous=restored.focus
    )
    assert [item.notice_id for item in result.items] == [str(n) for n in range(11, 0, -1)]
    assert result.focus.total == 16
    fresh = search(inbox, NoticeQuery(mode="refine", limit=40), date.today(), previous=result.focus)
    assert "后来新增" in fresh.text and "无关公文" not in fresh.text
    assert fresh.focus.offset == 0 and fresh.matched == 15


def test_absolute_offset_large_pages_and_end(memory, chat):
    seed(memory.inbox, 520)
    answer, _ = chat(
        "列出前十二条讲座", step(SEARCH, category="讲座", limit=12), {"content": "列表"}
    )
    assert numbers(answer) == list(range(1, 13))
    answer, _ = chat("看中间", step(SEARCH, offset=7, limit=15), {"content": "展示"})
    assert numbers(answer) == list(range(8, 23))
    answer, _ = chat("后面所有", step(SEARCH, mode="remaining"), {"content": "列出"})
    assert numbers(answer) == list(range(23, 521))
    fresh = search(memory.inbox, NoticeQuery(limit=10**50), date.today())
    assert fresh.count == 521
    answer, _ = chat("从开头重新开始", step(SEARCH, mode="refine", limit=3), {"content": "好"})
    assert numbers(answer) == [1, 2, 3]


def test_legacy_saved_page_and_next_without_history(memory, chat):
    seed(memory.inbox)
    _, requests = chat("翻页", step(SEARCH, mode="next"), {"content": "需要先查询"})
    assert results(requests[-1])[SEARCH]["status"] == "unavailable"
    memory.focus = NoticeFocus(
        filters=NoticeFilters(category="讲座"), items=("16", "15", "14", "13", "12")
    )
    answer, _ = chat("展开后面的", step(SEARCH, mode="remaining"), {"content": "展示"})
    assert numbers(answer) == list(range(6, 17))
    memory.clear_short_term()
    _, requests = chat("打开第11条", step(DETAIL, position=11), {"content": "需要先查询"})
    assert results(requests[-1])[DETAIL]["status"] == "query_first"


def test_next_analyze_requires_permission_and_does_not_share_other_pages(memory, chat, confirm):
    seed(memory.inbox)
    chat("查讲座", step(SEARCH, category="讲座"), {"content": "已查"})
    confirm.side_effect = [True, False]
    _, calls = chat(
        "分析下面两条",
        step(SEARCH, mode="next", limit=2, analyze=True),
        {"content": "虚构课程 06、虚构课程 07"},
    )
    assert "虚构课程 06" in str(calls[-1]) and "虚构课程 05" not in str(calls[-1])
    answer, calls = chat("分析剩下的", step(SEARCH, mode="remaining", analyze=True))
    assert "已取消共享" in answer and "虚构课程 08" not in str(calls)
    assert confirm.call_count == 2 and memory.focus is None


@pytest.mark.parametrize("params", [{"limit": 0}, {"offset": -1}, {"position": 0}])
def test_invalid_ranges_rejected(params, memory, chat, confirm):
    _, requests = chat("查询", step(SEARCH, **params), {"content": "参数无效"})
    assert "error" in results(requests[-1])[SEARCH]
    assert not confirm.called and memory.focus is None


def test_same_turn_continuation_renders_each_page_once(memory, chat):
    seed(memory.inbox)
    answer, _ = chat(
        "按顺序看完所有讲座",
        step(SEARCH, category="讲座", limit=4),
        step(SEARCH, mode="next", limit=7),
        step(SEARCH, mode="remaining"),
        {"content": "列好了。"},
    )
    assert numbers(answer) == list(range(1, 17))
    assert memory.focus.remaining == 0 and memory.focus.cursor == 16


def test_unresolved_task_choice_does_not_consume_notice_number(memory, chat, confirm):
    seed(memory.inbox)
    memory.board.save(TaskDraft(title="物理实验报告"))
    memory.board.save(TaskDraft(title="化学实验报告"))
    chat("删除实验报告", step("delete_tasks", targets=[{"target_title": "实验报告"}]))
    pending = memory.pending_choice
    assert pending
    chat("先看看学术讲座", step(SEARCH, category="讲座"), {"content": "列好了。"})
    answer, _ = chat("第一个", step(SEARCH, position=1), {"content": "这条。"})
    assert numbers(answer) == [1] and memory.pending_choice == pending
    assert not confirm.called and len(memory.board.tasks()) == 2
