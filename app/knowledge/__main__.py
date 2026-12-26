"""显式刷新公开页面，或在本机查看检索依据。不需要模型配置或校园认证。"""

import argparse
import sqlite3

from app.knowledge.catalog import CATALOG
from app.knowledge.index import index_path, publish, search


def main():
    cli = argparse.ArgumentParser(description="深大办事知识库 · 01.1 图书馆借还与续借")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="从图书馆更新公开指南")
    commands.add_parser("search", help="查看本地检索结果").add_argument("query")
    args = cli.parse_args()
    if args.command == "sync":
        try:
            from app.knowledge.collect import collect
        except ImportError:
            cli.error("更新需要安装采集依赖，请用 uv run --extra szu -m app.knowledge sync")
        try:
            docs = collect()
            publish(docs)
        except (OSError, sqlite3.Error, ValueError) as exc:
            cli.error(str(exc))
        print(f"已更新 {len(docs)} 页、{sum(len(d.sections) for d in docs)} 段 · {index_path()}")
        return
    matches = search(args.query)
    if not matches.passages:
        print("没有匹配的指南片段。")
        return
    print("同步时间 " + matches.synced_at if matches.synced_at else "使用内置摘要")
    for p in matches.passages:
        g = CATALOG[p.code]
        print(f"\n[{g.code}] {g.title} · 馆方更新 {p.updated}\n{p.text}\n{g.url}")


if __name__ == "__main__":
    main()
