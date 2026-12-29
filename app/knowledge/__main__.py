"""显式刷新公开页面，或在本机查看检索依据。不需要模型配置或校园认证。"""

import argparse
import sqlite3
from pathlib import Path

from app.knowledge import rerank
from app.knowledge.catalog import CATALOG, INVENTORY, TOPICS
from app.knowledge.embedding import VectorUnavailable, install_model
from app.knowledge.index import Matches, build_vectors, index_path, search


def explain(matches: Matches):
    print("检索方式", "词项 + 向量（RRF）" if matches.hybrid else "词项")
    if matches.vector_note:
        print("回退原因", matches.vector_note)
    if matches.rerank_note:
        print("重排提示", matches.rerank_note)
    selected = {p.code for p in matches.passages}
    for page in matches.ranking:
        mark = "返回" if page.segment.code in selected else "候选"
        cosine = "—" if page.cosine is None else f"{page.cosine:.4f}"
        rrf = "—" if page.rrf is None else f"{page.rrf:.6f}"
        logit = "—" if page.logit is None else f"{page.logit:.3f}"
        combined = "—" if page.logit is None else f"{page.relevance:.3f}"
        print(
            f"  {mark} {page.segment.code} · 词项排名 {page.lexical_rank or '—'}"
            f" · 向量排名 {page.vector_rank or '—'} · 余弦 {cosine} · RRF {rrf}"
            f" · 重排 {logit} · 综合分 {combined}"
        )


def main():
    cli = argparse.ArgumentParser(description="深圳大学公开办事知识库")
    commands = cli.add_subparsers(dest="command", required=True)
    update = commands.add_parser("sync", help="增量更新公开指南")
    update.add_argument("selection", nargs="?", default="", help="板块、专题、来源编号或站点域名")
    sources = commands.add_parser("sources", help="列出各专题的正文和导航入口")
    sources.add_argument("selection", nargs="?", default="", help="展开某板块或专题")
    embed = commands.add_parser("embed", help="从当前本机指南构建或更新向量索引")
    source = embed.add_mutually_exclusive_group()
    source.add_argument(
        "--download", action="store_true", help="从 Hugging Face 安装指定的 BGE 模型"
    )
    source.add_argument("--from-dir", type=Path, help="导入已下载的 BGE 模型目录")
    reranker = commands.add_parser("rerank", help="安装可选的本地 BGE 交叉编码器")
    model = reranker.add_mutually_exclusive_group(required=True)
    model.add_argument("--download", action="store_true", help="下载并校验固定版本")
    model.add_argument("--from-dir", type=Path, help="导入已下载的重排模型目录")
    lookup = commands.add_parser("search", help="查看本地检索结果")
    lookup.add_argument("query")
    lookup.add_argument("--lexical", action="store_true", help="只用原有词项检索")
    lookup.add_argument("--explain", action="store_true", help="显示各路排名和融合得分")
    args = cli.parse_args()
    if args.command == "sources":
        labels = {"entry": "仅入口", "archive": "已归档", "guide": "正文"}
        found = False
        for topic, name in TOPICS.items():
            if args.selection and args.selection not in (topic, topic.split(".")[0]):
                continue
            found = True
            guides = [g for g in INVENTORY.values() if g.topic == topic]
            counts = " · ".join(
                f"{v} {sum(g.kind == k for g in guides)}" for k, v in labels.items()
            )
            print(f"{topic} {name} · {counts}")
            if args.selection:
                for g in guides:
                    label = "核对摘要" if g.parser == "reviewed" else labels[g.kind]
                    print(f"  {g.code} {label} · {g.publisher} · {g.title} · {g.url}")
        if not found:
            cli.error("没有这个板块或专题")
        return
    if args.command == "rerank":
        try:
            rerank.install(index_path(), args.from_dir)
        except (OSError, VectorUnavailable) as exc:
            cli.error(str(exc))
        print("重排模型已安装，检索时自动加载。")
        return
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
            from app.knowledge.collect import sync
        except ImportError:
            cli.error("更新需要安装采集依赖，请用 uv run --extra szu -m app.knowledge sync")
        try:
            stats = sync(args.selection)
        except (OSError, sqlite3.Error, ValueError) as exc:
            cli.error(str(exc))
        print(
            f"更新 {stats.changed} 页 · 未变化 {stats.unchanged} 页 · 失败 {len(stats.failed)} 页"
        )
        for code, error in stats.failed.items():
            print(f"{code} {CATALOG[code].title} · {error}，保留上次内容或内置摘要")
        if stats.failed:
            cli.exit(1)
        return
    matches = search(args.query, hybrid=not args.lexical)
    if args.explain:
        explain(matches)
    if not matches.passages:
        print("没有匹配的指南片段。")
        return
    for p in matches.passages:
        g = CATALOG[p.code]
        origin = "同步于 " + p.synced_at if p.synced_at else "内置摘要"
        if g.kind == "entry":
            origin = "仅供导航"
        print(f"\n[{g.code}] {g.title} · {g.publisher} · {origin}")
        print(f"{g.scope} · 页面日期 {p.updated or '未标注'}\n{p.text}\n{g.url}")


if __name__ == "__main__":
    main()
