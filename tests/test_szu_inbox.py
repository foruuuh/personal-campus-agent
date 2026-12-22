"""只使用临时 SQLite、虚构公文和离线请求。"""

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from app.db.database import open_database
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

pytest.importorskip("bs4")
pytest.importorskip("playwright.sync_api")

from app.campus.szu import (
    BoardError,
    LoginRequired,
    NoticeDetail,
    NoticeInbox,
    NoticePreview,
    SZUNoticeClient,
)
from app.campus.szu import __main__ as cli
from app.campus.szu.schemas import CATEGORIES


def notice(number, category="学术讲座", title="示例", **values):
    return NoticePreview(notice_id=str(number), category=category, title=title, **values)


def board(*items):
    client = MagicMock(spec=SZUNoticeClient)
    client.__enter__.return_value = client
    client.get_latest.return_value = list(items)
    client.get_notices.side_effect = lambda name: [i for i in items if i.category == name]
    client.get_detail.side_effect = lambda i: NoticeDetail(
        notice_id=i.notice_id,
        id_key=i.id_key,
        title=i.title,
        body="虚构正文",
        published_at=datetime(2026, 1, 10, 8, 10, tzinfo=timezone(timedelta(hours=8))),
    )
    return client


@pytest.fixture
def sessions(tmp_path):
    with open_database(tmp_path / "inbox.db") as factory:
        yield factory


def test_incremental_sync_checks_home_then_only_changed_sections(tmp_path):
    sections = {
        name: [notice(i * 100 + j, name) for j in range(30)] for i, name in enumerate(CATEGORIES, 1)
    }
    home = [item for section in sections.values() for item in section[:10]]
    client = board(*home)
    client.get_notices.side_effect = sections.__getitem__
    path = tmp_path / "inbox.db"
    with open_database(path) as sessions:
        inbox = NoticeInbox(sessions)
        first = inbox.sync(client)
        assert first.added == 180 and first.updated == 0
        assert inbox.unread_count() == 180
        assert client.get_notices.call_count == 6
        inbox.mark_read(home[0].notice_id)

    # 重开数据库。置顶顺序变化不算新增，无需再请求栏目页。
    with open_database(path) as sessions:
        inbox = NoticeInbox(sessions)
        client.reset_mock()
        client.get_latest.return_value = home[::-1]
        again = inbox.sync(client)
        assert (again.added, again.updated, len(again.skipped_categories)) == (0, 0, 6)
        client.get_latest.assert_called_once()
        client.get_notices.assert_not_called()

        # 旧编号补发，不能只看最大编号或日期。
        client.get_latest.return_value.append(notice(7))
        delta = inbox.sync(client)
        client.get_notices.assert_called_once_with("学术讲座")
        assert delta.new_ids == ("7",) and inbox.unread_count() == 180
        client.get_detail.assert_not_called()


def test_same_id_merged_different_ids_with_same_title_preserved(sessions):
    inbox = NoticeInbox(sessions)
    client = board(notice(1, event_time="周五"), notice(2))
    client.get_notices.side_effect = lambda name: [notice(1, name, location="教室 A")]
    result = inbox.sync(client)
    assert result.added == 2
    items = inbox.list_notices(category="讲座")
    assert len(items) == 2
    merged = next(i for i in items if i.notice_id == "1")
    assert (merged.event_time, merged.location) == ("周五", "教室 A")
    assert inbox.sync(client, force=True).updated == 0
    assert inbox.unread_count() == 2


def test_partial_failure_retries_even_if_forced_check_failed(sessions):
    inbox = NoticeInbox(sessions)
    client = board(notice(42))
    inbox.sync(client)

    def fail(name):
        if name == "学术讲座":
            raise BoardError("栏目暂不可用")
        return [notice(9, name)] if name == "科研动态" else []

    client.get_notices.side_effect = fail
    partial = inbox.sync(client, force=True)
    assert partial.new_ids == ("9",)
    assert partial.failures == {"学术讲座": "栏目暂不可用"}
    client.get_notices.reset_mock()
    client.get_notices.side_effect = lambda _: [notice(42), notice(40)]
    assert inbox.sync(client).new_ids == ("40",)
    client.get_notices.assert_called_once_with("学术讲座")
    assert inbox.unread_count() == 3


def test_login_expiry_discards_batch_and_checkpoints(sessions):
    inbox = NoticeInbox(sessions)
    inbox.sync(board(notice(12)))
    client = board(notice(13, "教务教学"), notice(14, "科研动态"))
    client.get_notices.side_effect = [[notice(21)], LoginRequired("认证过期")]
    with pytest.raises(LoginRequired):
        inbox.sync(client)
    assert [i.notice_id for i in inbox.list_notices()] == ["12"]
    assert inbox.sync(board(*client.get_latest.return_value)).added == 2
    assert inbox.unread_count() == 3


def test_checkpoint_write_failure_rolls_back_notices(sessions):
    inbox = NoticeInbox(sessions)
    with sessions.begin() as db:
        db.execute(
            text("""CREATE TRIGGER stop_checkpoint BEFORE INSERT ON szu_section_state
            BEGIN SELECT RAISE(ABORT, 'simulate failed save'); END""")
        )
    with pytest.raises(IntegrityError):
        inbox.sync(board(notice(41)))
    assert inbox.list_notices() == []
    with sessions.begin() as db:
        db.execute(text("DROP TRIGGER stop_checkpoint"))
    assert inbox.sync(board(notice(41))).added == 1


def test_body_cached_on_read_survives_reopen_and_preserves_timezone(tmp_path):
    client = board(notice(3, id_key="nid"))
    path = tmp_path / "cache.db"
    with open_database(path) as sessions:
        inbox = NoticeInbox(sessions)
        inbox.sync(client)
        with pytest.raises(BoardError, match="联网"):
            inbox.read_notice(3)
        assert inbox.unread_count() == 1
        detail = inbox.read_notice(3, client=client)
        assert inbox.list_notices()[0].cached
        assert detail.url.endswith("nid=3")
        when = inbox.list_notices()[0].read_at
    with open_database(path) as sessions:
        inbox = NoticeInbox(sessions)
        cached = inbox.read_notice(3)
        assert cached == detail and cached.published_at.utcoffset() == timedelta(hours=8)
        assert inbox.list_notices()[0].read_at == when
        inbox.mark_read(3, read=False)
        assert inbox.unread_count() == 1
        assert inbox.read_notice(3, client=client) == detail
        assert inbox.unread_count() == 0
        client.get_detail.assert_called_once()


def test_correction_preserves_read_state_invalidates_old_detail(sessions):
    inbox = NoticeInbox(sessions)
    first = board(notice(1))
    inbox.sync(first)
    inbox.read_notice(1, client=first)
    read_at = inbox.list_notices()[0].read_at
    changed = board(notice(1, title="时间更正"))
    result = inbox.sync(changed)
    assert (result.added, result.updated) == (0, 1)
    (row,) = inbox.list_notices()
    assert row.title == "时间更正" and row.read_at == read_at and not row.cached
    assert inbox.read_notice(1, client=changed).title == "时间更正"


def test_failed_read_does_not_change_state_or_replace_cache(sessions):
    inbox = NoticeInbox(sessions)
    client = board(notice(1), notice(2))
    inbox.sync(client)
    saved = inbox.read_notice(1, client=client)
    inbox.mark_read(1, read=False)
    client.get_detail.side_effect = BoardError("暂不可用")
    for key in (1, 2):
        with pytest.raises(BoardError, match="暂不可用"):
            inbox.read_notice(key, client=client, refresh=True)
    assert inbox.unread_count() == 2
    assert inbox.read_notice(1) == saved
    client.get_detail.side_effect = lambda _: NoticeDetail(notice_id="2", body="错误编号")
    with pytest.raises(BoardError, match="编号"):
        inbox.read_notice(1, client=client, refresh=True)
    assert inbox.read_notice(1) == saved


def test_list_changes_while_downloading_cannot_cache_obsolete_body(sessions):
    inbox = NoticeInbox(sessions)
    client = board(notice(1))
    inbox.sync(client)

    def race(_):
        inbox.sync(board(notice(1, title="新标题")))
        return NoticeDetail(notice_id="1", body="过期正文")

    client.get_detail.side_effect = race
    with pytest.raises(BoardError, match="列表已更新"):
        inbox.read_notice(1, client=client)
    (row,) = inbox.list_notices()
    assert row.title == "新标题" and not row.is_read and not row.cached


def test_scope_filters_pagination_and_account_isolation(sessions):
    inbox = NoticeInbox(sessions)
    other = NoticeInbox(sessions, owner_id=2)
    client = board(notice(2), notice(10), notice(3, "科研动态", listed_on=date(2026, 5, 1)))
    inbox.sync(client)
    assert other.list_notices() == []
    with pytest.raises(BoardError):
        other.mark_read(3)
    other.sync(client)
    assert [i.notice_id for i in inbox.list_notices(limit=2)] == ["3", "10"]
    assert inbox.list_notices(offset=2)[0].notice_id == "2"
    assert inbox.mark_all_read(category="讲座") == 2
    assert inbox.mark_all_read(category="学术讲座") == 0
    assert inbox.unread_count(category="科研") == 1
    assert inbox.list_notices(unread_only=True)[0].notice_id == "3"
    assert inbox.mark_all_read() == 1
    assert inbox.unread_count() == 0 and other.unread_count() == 3
    assert other.read_notice(2, client=client)
    assert not any(i.cached for i in inbox.list_notices())


def test_single_section_does_not_advance_home_progress(sessions):
    inbox = NoticeInbox(sessions)
    client = board(notice(5), notice(6, "教务教学"))
    assert inbox.sync(client, category="讲座").new_ids == ("5",)
    client.get_latest.assert_not_called()
    client.get_notices.assert_called_once_with("学术讲座")
    assert inbox.sync(client).new_ids == ("6",)
    assert client.get_notices.call_count == 7


def test_cli_sync_offline_and_read_commands_do_not_contact_browser_when_local(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("CAMPUS_DB_PATH", str(tmp_path / "cli.db"))
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    client = board(notice(1), notice(2))
    browser = Mock(return_value=client)
    monkeypatch.setattr(cli, "SZUNoticeClient", browser)

    def run(args, answers):
        monkeypatch.setattr(cli.sys, "argv", ["szu", *args])
        monkeypatch.setattr("builtins.input", Mock(side_effect=answers))
        assert cli.main() == 0
        return capsys.readouterr().out

    out = run(["--sync", "--limit", "1"], ["1", "下页", "上页", ""])
    assert "新增 2 条" in out and "虚构正文" in out and "第 2 页" in out
    out = run(["--local"], ["未读 1", "1", "已读 2", ""])
    assert "虚构正文" in out and "未读 0 条" in out
    out = run(["--local", "--unread"], ["全部", "未读 1", "全部已读", "取消", ""])
    assert "没有未读公文" in out and "未读 1 条" in out
    out = run(["--local", "--unread"], ["全部已读", "确认", ""])
    assert "没有未读公文" in out
    browser.assert_called_once()
    client.get_detail.assert_called_once()
