"""临时浏览、同步到本地或离线阅读公文。三种模式都不加载聊天模型。"""

import argparse
import sys

from sqlalchemy.exc import SQLAlchemyError

from app.db.database import open_database

from .client import SZUNoticeClient
from .inbox import NoticeInbox
from .schemas import CATEGORIES, BoardError, LoginRequired, NoticeDetail, NoticePreview


def _show(detail: NoticeDetail) -> None:
    print(f"\n{detail.title or '公文 ' + detail.notice_id}")
    if detail.publisher:
        print(detail.publisher)
    if detail.published_at:
        print(f"发布于 {detail.published_at:%Y-%m-%d %H:%M}")
    if detail.updated_at:
        print(f"更新于 {detail.updated_at:%Y-%m-%d %H:%M}")
    if detail.event_time:
        print("活动时间", detail.event_time)
    if detail.location:
        print("地点", detail.location)
    print(detail.url)
    if detail.body:
        print(f"\n{detail.body}")
    if detail.has_media_or_links:
        print("\n原文含图片或链接，附件和图片内容请到公文通查看。")


def _list(notices: list[NoticePreview]) -> None:
    if not notices:
        print("该栏目暂时没有公文。")
    for index, notice in enumerate(notices, 1):
        print(f"{index:2}. {notice.listed_on or '日期未标明'}  {notice.category}  {notice.title}")


def _browse(client: SZUNoticeClient, args: argparse.Namespace) -> None:
    source = args.category or ("全部" if args.all else "首页")
    while True:
        if source in ("首页", "全部"):
            notices = client.get_latest(limit=args.limit, include_categories=source == "全部")
        else:
            notices = client.get_notices(source, limit=args.limit)
        _list(notices)
        if args.first:
            if notices:
                _show(client.get_detail(notices[0]))
            return
        if not sys.stdin.isatty():
            return
        print("\n可切换到首页、全部或" + "、".join(CATEGORIES.values()))
        while True:
            choice = input("输入序号读正文，输入栏目名切换，回车退出：").strip()
            if not choice or choice.lower() == "q":
                return
            if choice in ("首页", "全部", *CATEGORIES, *CATEGORIES.values()):
                source = choice
                break
            if not choice.isdecimal() or len(choice) > 3 or not 1 <= int(choice) <= len(notices):
                print("请输入有效的序号或栏目名。")
                continue
            try:
                _show(client.get_detail(notices[int(choice) - 1]))
            except LoginRequired:
                raise
            except BoardError as exc:
                print(f"读取此条失败，{exc}", file=sys.stderr)


def _browse_inbox(
    inbox: NoticeInbox, args: argparse.Namespace, client: SZUNoticeClient | None
) -> None:
    offset = 0
    unread = args.unread
    while True:
        items = inbox.list_notices(
            category=args.category, unread_only=unread, limit=args.limit, offset=offset
        )
        if offset and not items:
            print("已到最后一页。")
            offset -= args.limit
            continue
        count = inbox.unread_count(category=args.category)
        print(
            f"\n本地收件箱 · {args.category or '全部栏目'} · 未读 {count} 条 · 第 {offset // args.limit + 1} 页"
        )
        if not items:
            print("没有未读公文。" if unread else "暂无本地公文，可用 --sync 同步。")
        for n, item in enumerate(items, 1):
            status = "已读" if item.is_read else "未读"
            cached = " · 已缓存" if item.cached else ""
            print(
                f"{n:2}. [{status}{cached}] {item.listed_on or '日期未标明'}  {item.category}  {item.title}"
            )
        if args.first:
            if items:
                _show(inbox.read_notice(items[0].notice_id, client=client))
            return
        if not sys.stdin.isatty():
            return

        print("序号读正文 · 已读 1 / 未读 1 · 全部已读" + (" · 刷新 1" if client else ""))
        choice = input("未读 / 全部 · 上页 / 下页 · 回车退出：").strip()
        if not choice or choice.lower() == "q":
            return
        if choice in ("未读", "全部"):
            unread = choice == "未读"
            offset = 0
            continue
        if choice in ("上页", "下页"):
            offset = max(0, offset + (args.limit if choice == "下页" else -args.limit))
            continue
        if choice == "全部已读":
            if (
                input(
                    f"将{args.category or '全部栏目'}的 {count} 条未读公文标为已读？输入“确认”继续："
                ).strip()
                == "确认"
            ):
                inbox.mark_all_read(category=args.category)
                offset = 0
            continue
        action, _, number = choice.rpartition(" ")
        if (
            action not in ("", "已读", "未读", "刷新")
            or not number.isdecimal()
            or len(number) > 3
            or not 1 <= int(number) <= len(items)
        ):
            print("请输入当前页的序号或上方命令。")
            continue
        key = items[int(number) - 1].notice_id
        try:
            if action in ("已读", "未读"):
                inbox.mark_read(key, read=action == "已读")
            else:
                _show(inbox.read_notice(key, client=client, refresh=action == "刷新"))
        except LoginRequired:
            raise
        except BoardError as exc:
            print(f"操作失败，{exc}", file=sys.stderr)


def _inbox(args: argparse.Namespace, client: SZUNoticeClient | None = None) -> int:
    with open_database() as sessions:
        inbox = NoticeInbox(sessions)
        status = 0
        if client is not None:
            result = inbox.sync(client, category=args.category, force=args.all)
            print(
                f"新增 {result.added} 条，更新 {result.updated} 条，"
                f"跳过 {len(result.skipped_categories)} 个未变化栏目，"
                f"收件箱共 {inbox.unread_count()} 条未读。"
            )
            for name, reason in result.failures.items():
                print(f"{name}同步不完整，下次将重试。{reason}", file=sys.stderr)
                status = 1
            if not args.first and not sys.stdin.isatty():
                return status
        _browse_inbox(inbox, args, client)
        return status


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.campus.szu", description="登录深圳大学公文通，浏览列表和正文。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--sync", action="store_true", help="增量同步到 SQLite，再浏览本地收件箱")
    mode.add_argument("--local", action="store_true", help="只使用本地收件箱，不打开浏览器")
    parser.add_argument(
        "--unread", action="store_true", help="只显示未读公文，配合 --sync 或 --local"
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--category", choices=[*CATEGORIES, *CATEGORIES.values()], help="只查一个栏目"
    )
    group.add_argument(
        "--all", action="store_true", help="检查首页和六个栏目的第一页，同步时强制复查"
    )
    parser.add_argument("--limit", type=int, default=10, help="最多展示多少条（默认 10）")
    parser.add_argument("--first", action="store_true", help="同时读取第一条正文并退出")
    args = parser.parse_args()
    if not 1 <= args.limit <= 200:
        parser.error("--limit 需在 1 到 200 之间")
    if args.unread and not (args.local or args.sync):
        parser.error("--unread 需搭配 --local 或 --sync")
    if args.local and args.all:
        parser.error("--local 已包含本地所有栏目，不需要 --all")
    try:
        if args.local:
            return _inbox(args)
        with SZUNoticeClient() as client:
            print(
                "请在新窗口完成学校认证，选择「阅览用户」并进入公文通。请保留浏览器窗口。",
                flush=True,
            )
            client.login()
            if args.sync:
                return _inbox(args, client)
            _browse(client, args)
        return 0
    except BoardError as exc:
        print(f"获取失败，{exc}", file=sys.stderr)
        return 1
    except SQLAlchemyError:
        print("读写收件箱失败，请检查数据库路径、可用空间或稍后重试。", file=sys.stderr)
        return 1
    except (EOFError, KeyboardInterrupt):
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
