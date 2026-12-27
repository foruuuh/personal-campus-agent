"""显式刷新公开页面，或在本机查看检索依据。不需要模型配置或校园认证。"""

import argparse
import sqlite3
from pathlib import Path

from app.knowledge.catalog import CATALOG
from app.knowledge.embedding import VectorUnavailable, install_model
from app.knowledge.index import Matches, build_vectors, index_path, publish, search


def explain(matches: Matches):
    print("检索方式", "词项 + 向量（RRF）" if matches.hybrid else "词项")
    if matches.vector_note:
        print("回退原因", matches.vector_note)
    selected = {p.code for p in matches.passages}
    for page in matches.ranking:
        mark = "返回" if page.segment.code in selected else "候选"
        cosine = "—" if page.cosine is None else f"{page.cosine:.4f}"
        rrf = "—" if page.rrf is None else f"{page.rrf:.6f}"
        print(
            f"  {mark} {page.segment.code} · 词项排名 {page.lexical_rank or '—'}"
            f" · 向量排名 {page.vector_rank or '—'} · 余弦 {cosine} · RRF {rrf}"
        )


def main():
    cli = argparse.ArgumentParser(description="深大办事知识库 · 图书馆借还、入馆、读者证与咨询")
    commands = cli.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="从图书馆更新公开指南")
    embed = commands.add_parser("embed", help="从当前本机指南构建或更新向量索引")
    source = embed.add_mutually_exclusive_group()
    source.add_argument(
        "--download", action="store_true", help="从 Hugging Face 安装指定的 BGE 模型"
    )
    source.add_argument("--from-dir", type=Path, help="导入已下载的 BGE 模型目录")
    lookup = commands.add_parser("search", help="查看本地检索结果")
    lookup.add_argument("query")
    lookup.add_argument("--lexical", action="store_true", help="只用原有词项检索")
    lookup.add_argument("--explain", action="store_true", help="显示各路排名和融合得分")
    args = cli.parse_args()
    if args.command == "embed":
        try:
            if args.download or args.from_dir:
                install_model(index_path(), args.from_dir)
            report = build_vectors()
        except (OSError, ValueError, sqlite3.Error, VectorUnavailable) as exc:
            cli.error(str(exc))
        print(f"向量索引已就绪 · {report.total} 段，本次编码 {report.encoded} 段")
        return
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
    matches = search(args.query, hybrid=not args.lexical)
    if args.explain:
        explain(matches)
    if not matches.passages:
        print("没有匹配的指南片段。")
        return
    print("同步时间 " + matches.synced_at if matches.synced_at else "使用内置摘要")
    for p in matches.passages:
        g = CATALOG[p.code]
        updated = f"馆方更新 {p.updated}" if p.updated else "馆方未标注更新日期"
        print(f"\n[{g.code}] {g.title} · {updated}\n{p.text}\n{g.url}")


if __name__ == "__main__":
    main()
