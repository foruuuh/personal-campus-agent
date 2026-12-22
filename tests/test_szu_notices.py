"""只用虚构 HTML 和模拟的 Playwright 请求，禁止测试访问校园网。"""

from datetime import date, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

pytest.importorskip("bs4")
pytest.importorskip("playwright.sync_api")

from app.campus.szu import BoardError, BoardFormatError, LoginRequired, SZUNoticeClient
from app.campus.szu import __main__ as cli
from app.campus.szu import client as transport
from app.campus.szu.parser import decode_html, parse_detail, parse_list
from app.campus.szu.schemas import BOARD_HOME, CATEGORIES, NoticeRef

HOME = """
<table>
<tr><td><strong><font>学术讲座</font></strong></td></tr>
<tr><td><a href="view.asp?id=81&amp;display=1"
  title="时间：周四 14:00&#10;地点：教室 A&#10;专题：视觉学习">视觉…</a></td>
  <td>12/31 12:30</td></tr>
<tr><td><strong>科研动态</strong></td></tr>
<tr><td><a href="/board/view.asp?id=92" title="科研项目申报">科研…</a></td><td>1/1</td></tr>
<tr><td><a href="./view.asp?id=81">重复链接</a></td></tr>
</table>
"""
SECTION = """<table><tr><td><a href="view.asp?id=81">视觉学习</a></td></tr>
<tr><td><a href="view.asp?id=83">丽湖｜教室｜讲座</a></td></tr></table>"""
DETAIL = """<table>
<tr><td>示例学院（同学 1234567890） 2026/12/21 09:05:00</td></tr>
<tr><td valign="TOP" height="300">
<script>脚本</script><style>样式</style>
<p>主题<strong>分享</strong> &amp; 讨论</p><p>讲座时间：周五 15:00<br>地点：教室 B</p>
<table><tr><td>第一环节</td><td>问答</td></tr></table>
<p>结束</p><p>更新时间：2026/12/22 11:00:00</p>
</td></tr></table>"""


def test_home_sections_and_lecture_metadata():
    a, b = parse_list(HOME, today=date(2027, 1, 2))
    assert (a.notice_id, a.title, a.category) == ("81", "视觉学习", "学术讲座")
    assert (a.event_time, a.location) == ("周四 14:00", "教室 A")
    assert a.listed_on == date(2026, 12, 31)
    assert b.listed_on == date(2027, 1, 1)
    assert b.category == "科研动态" and b.title == "科研项目申报"
    assert a.url == BOARD_HOME + "view.asp?id=81"


@pytest.mark.parametrize("encoding", ["gbk", "gb2312", "utf-8", "utf-8-sig"])
def test_detail_with_nested_table_and_publisher(encoding):
    item = parse_list(HOME)[0]
    d = parse_detail(decode_html(DETAIL.encode(encoding)), item)
    assert d.title == item.title and d.publisher == "示例学院"
    assert d.published_at.utcoffset() == timedelta(hours=8)
    assert d.updated_at > d.published_at
    assert d.body == "主题分享 & 讨论\n讲座时间：周五 15:00\n地点：教室 B\n第一环节\n问答\n结束"
    assert d.location == "教室 B" and d.event_time == "周五 15:00"
    assert "1234567890" not in d.model_dump_json()


def test_invalid_links_are_ignored_and_only_canonical_article_url_is_kept():
    hrefs = [
        "//example.org/board/view.asp?id=9",
        "/view.asp?id=3",
        "javascript:void(0)",
        "view.asp?id=13&id=14",
        "view.asp?id=word",
        "/board/view.asp?nid=23&x=y",
    ]
    html = "".join(f'<a href="{href}">测试</a>' for href in hrefs)
    items = parse_list(html, "科研动态")
    assert [p.url for p in items] == [BOARD_HOME + "view.asp?nid=23"]


def test_missing_page_is_not_an_empty_list_or_valid_notice():
    assert parse_list("<p>暂无公文</p>", "学术讲座") == []
    with pytest.raises(BoardFormatError):
        parse_list("<h1>服务维护中</h1>")
    with pytest.raises(BoardFormatError):
        parse_detail("<p>已撤回</p>", NoticeRef(notice_id="1"))
    poster = parse_detail(
        '<td height=300 valign=top><img src="image.jpg"></td>', NoticeRef(notice_id="2")
    )
    assert poster.has_media_or_links and not poster.body


def response(html="", status=200):
    return SimpleNamespace(status=status, body=lambda: html.encode("gbk"), dispose=Mock())


@pytest.fixture
def client(monkeypatch):
    instance = SZUNoticeClient()
    get = Mock(side_effect=AssertionError("unexpected request"))
    instance._context = SimpleNamespace(request=SimpleNamespace(get=get))
    monkeypatch.setattr(
        transport, "time", SimpleNamespace(sleep=Mock(), monotonic=transport.time.monotonic)
    )
    return instance, get


def test_latest_and_explicit_details_are_read_only_and_not_stale(client):
    board, get = client
    get.side_effect = [
        response(HOME),
        response(DETAIL),
        response(DETAIL.replace("教室 B", "教室 C")),
    ]
    previews = board.get_latest()
    assert len(previews) == 2 and get.call_count == 1
    assert board.get_detail(previews[0]).location == "教室 B"
    assert board.get_detail(previews[0].notice_id).location == "教室 C"
    assert all(call.kwargs["max_redirects"] == 0 for call in get.call_args_list)
    with pytest.raises(ValidationError):
        board.get_detail("https://example.org/")
    assert get.call_count == 3


@pytest.mark.parametrize("name", ["讲座", "学术讲座"])
def test_section_query_and_retry(client, name):
    board, get = client
    error, ok = response(status=503), response(SECTION)
    get.side_effect = [error, ok]
    rows = board.get_notices(name)
    assert len(rows) == 2 and rows[1].location == "丽湖｜教室"
    assert get.call_count == 2
    assert get.call_args.args == (BOARD_HOME + "infolist.asp?infotype=%BD%B2%D7%F9",)
    error.dispose.assert_called_once()
    ok.dispose.assert_called_once()
    with pytest.raises(ValueError):
        board.get_notices("其他")


def test_all_sections_partial_results_and_deduplication(client):
    board, get = client
    get.side_effect = [response(HOME), response(status=404)] + [response(SECTION)] * 5
    with pytest.warns(UserWarning, match="教务教学"):
        items = board.get_latest(include_categories=True)
    assert {i.notice_id for i in items} == {"81", "83", "92"}
    assert get.call_count == 1 + len(CATEGORIES)


@pytest.mark.parametrize(
    "status, page", [(302, ""), (403, ""), (200, "<title>统一身份认证平台</title>")]
)
def test_unavailable_session(client, status, page):
    board, get = client
    get.side_effect = [response(page, status)]
    with pytest.raises(LoginRequired):
        board.get_latest()
    assert get.call_count == 1


def test_redirect_on_detail_rechecks_home(client):
    board, get = client
    get.side_effect = [
        response(status=302),
        response(HOME),
        response(status=302),
        response(status=302),
    ]
    with pytest.raises(BoardError, match="本条公文") as exc:
        board.get_detail(29)
    assert not isinstance(exc.value, LoginRequired)
    with pytest.raises(LoginRequired):
        board.get_detail(29)
    assert get.call_count == 4 and get.call_args.args == (BOARD_HOME,)


def test_login_stays_in_the_browser_and_detects_the_board_in_a_new_tab(client):
    board, get = client
    login = Mock(url="https://login.example.org/")
    listing = Mock(url=BOARD_HOME)
    listing.locator.return_value.count.return_value = 1
    context = board._context
    context.new_page = Mock(return_value=login)
    context.pages = [login]
    login.wait_for_timeout.side_effect = lambda _: context.pages.append(listing)
    board.login()
    login.locator.assert_not_called()
    login.goto.assert_called_once_with(BOARD_HOME, wait_until="domcontentloaded", timeout=30000)
    get.assert_not_called()
    with pytest.raises(LoginRequired, match="超时"):
        board.login(timeout=0)


def test_cli_reads_first_only_and_closes_browser(client, monkeypatch, capsys):
    board, get = client
    get.side_effect = [response(SECTION), response(DETAIL)]
    monkeypatch.setattr(SZUNoticeClient, "__enter__", lambda self: self)
    monkeypatch.setattr(board, "login", Mock())
    monkeypatch.setattr(cli, "SZUNoticeClient", lambda: board)
    monkeypatch.setattr("sys.argv", ["szu", "--category", "讲座", "--limit", "1", "--first"])
    assert cli.main() == 0
    out = capsys.readouterr().out
    assert "视觉学习" in out and "第一环节" in out and "丽湖" not in out
    assert get.call_count == 2 and board._context is None


def test_same_login_can_switch_sections_and_continue_after_a_withdrawn_notice(
    client, monkeypatch, capsys
):
    board, get = client
    get.side_effect = [response(HOME), response(SECTION), response(status=404), response(DETAIL)]
    monkeypatch.setattr(cli.sys, "stdin", SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr("builtins.input", Mock(side_effect=["讲座", "1", "2", ""]))
    cli._browse(board, SimpleNamespace(category=None, all=False, first=False, limit=10))
    out, err = capsys.readouterr()
    assert "科研项目申报" in out and "丽湖" in out and "第一环节" in out
    assert "404" in err and get.call_count == 4


def test_network_error_does_not_expose_private_request_data(client):
    board, get = client
    get.side_effect = transport.Error("private request detail")
    with pytest.raises(BoardError) as error:
        board.get_latest()
    assert "private" not in str(error.value) and get.call_count == 2


def test_session_expiry_does_not_look_like_a_partial_success(client):
    board, get = client
    get.side_effect = [response(HOME), response("<title>统一身份认证平台</title>")]
    with pytest.raises(LoginRequired):
        board.get_latest(include_categories=True)
    assert get.call_count == 2


def test_no_session_after_exit():
    with pytest.raises(BoardError, match="with SZUNoticeClient"):
        SZUNoticeClient().get_latest()


def test_cancel_during_request_releases_response_and_stops_before_next_section():
    interrupted = Mock(side_effect=[False, True])
    board = SZUNoticeClient(cancelled=interrupted)
    page = response(HOME)
    get = Mock(return_value=page)
    board._context = SimpleNamespace(request=SimpleNamespace(get=get))
    with pytest.raises(LoginRequired, match="取消"):
        board.get_latest(include_categories=True)
    get.assert_called_once()
    page.dispose.assert_called_once()


@pytest.mark.parametrize(
    "address",
    [
        "http://authserver.szu.edu.cn/authserver/login",
        "https://authserver.szu.edu.cn.example.org/authserver/login",
        "https://authserver.szu.edu.cn/authserver/logout",
        "https://example.org/authserver/login",
    ],
)
def test_headless_login_rejects_other_origins_before_typing(address):
    from app.campus.szu.auth import Credentials, submit_form

    page = Mock(url=address)
    with pytest.raises(LoginRequired, match="认证地址"):
        submit_form(page, Credentials("demo", "test"), None, lambda: None)
    page.locator.return_value.locator.assert_not_called()


def test_offline_headless_school_form_and_manual_verification():
    """全程拦截请求，使用虚构表单验证真实 Chromium 的可见性选择和跳转。"""
    from app.campus.szu.auth import Credentials

    login = "https://authserver.szu.edu.cn/authserver/login"
    form = """
    <form id="pwdFromId" hidden><input id="username"></form>
    <form id="pwdFromId" method="post" action="/authserver/login">
        <input id="username" name="u">
        <input id="password" name="p" type="password">
        <div id="captchaImg" style="height:30px;width:100px;">mock</div>
        <input id="captcha" name="c">
        <button id="login_submit">login</button>
    </form>"""
    posts = []

    def respond(route):
        request = route.request
        if request.url == BOARD_HOME:
            if not posts:
                return route.fulfill(
                    content_type="text/html",
                    body=f'<a href="{login}">login</a><script>document.links[0].click()</script>',
                )
            return route.fulfill(content_type="text/html", body=HOME)
        if request.url != login:
            return route.abort()
        if request.method == "POST":
            posts.append(request.post_data)
            return route.fulfill(
                content_type="text/html",
                body=f'<a href="{BOARD_HOME}">board</a><script>document.links[0].click()</script>',
            )
        return route.fulfill(content_type="text/html", body=form)

    client = SZUNoticeClient(headless=True)
    try:
        client.__enter__()
    except BoardError as exc:
        pytest.skip(f"当前机器未安装测试用浏览器：{exc}")
    try:
        client._browser.route("**/*", respond)
        credentials = Credentials("fictional", "dummy")
        with pytest.raises(LoginRequired, match="验证码"):
            client.login(timeout=5, credentials=credentials)
        assert not posts
        client._browser.pages[0].close()
        captcha = Mock(return_value="ABCD")
        assert client.login(timeout=5, credentials=credentials, captcha=captcha)
        assert posts == ["u=fictional&p=dummy&c=ABCD"]
        assert captcha.call_args.args[0].startswith(b"\x89PNG")
    finally:
        client.__exit__()
