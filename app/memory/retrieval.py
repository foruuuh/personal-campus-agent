"""只给本轮有权使用或请求授权的记录排序。FTS 索引仅在内存中存活一轮。"""

import sqlite3
from contextlib import closing

from app.memory.vendor.deermem_relevance import build_idf, lexical_relevance, tokenize

# 维度的检索文本，不是判断用户意图的路由。
DESCRIPTIONS = {
    "interest": "兴趣 爱好 兴致",
    "goal": "目标 志向",
    "skill": "能力 技能 基础",
    "habit": "习惯",
}


def bm25(query, corpus):
    tokens = tokenize(query) if isinstance(query, str) else query
    terms = list(dict.fromkeys(tokens))[:64]
    if not terms or not corpus:
        return {}
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute("CREATE VIRTUAL TABLE docs USING fts5(content)")
        except sqlite3.OperationalError as exc:
            if "no such module" not in str(exc):
                raise
            return {}
        db.executemany(
            "INSERT INTO docs(rowid, content) VALUES (?,?)",
            ((i, " ".join(doc)) for i, doc in enumerate(corpus, 1)),
        )
        expression = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        hits = db.execute(
            "SELECT rowid FROM docs WHERE docs MATCH ? ORDER BY rank, rowid", (expression,)
        )
        return {key - 1: 1 / (rank + 1) for rank, (key,) in enumerate(hits)}


def retrieve(items, question, plan, *, exclude=()):
    """无检索请求时只返回核心，主动检索可指定场景和相关维度。"""
    scene = plan.scene if plan else None
    wanted = set(plan.use) if plan else set()
    styles = set(plan.style_slots) if plan else set()
    query = question[:1024]
    pool = []
    core = []
    for item in items:
        if item.slot in exclude or item.access == "local":
            continue
        if item.category == "preference" and (
            (scene and item.scene != scene) or (styles and item.slot not in styles)
        ):
            continue
        if item.access == "core" and plan is not None and item.kind == "claim":
            # 身份与计时资料使用按字段查询工具，避免占用画像检索的返回预算。
            continue
        if item.access == "core":
            core.append(item)
        elif plan and item.kind == "portrait":
            pool.append(item)
    core.sort(key=lambda x: x.updated, reverse=True)
    if not pool:
        return core
    # 每轮只分词一次，词频、全文检索和相关性评分共用同一份词表。
    query_tokens = tokenize(query)
    corpus = [tokenize(i.value) for i in pool]
    idf = build_idf(corpus)
    matches = bm25(query_tokens, corpus)
    ranked = []
    for index, item in enumerate(pool):
        lexical = lexical_relevance(
            query, item.value, idf=idf, query_tokens=query_tokens, content_tokens=corpus[index]
        )
        relevant = item.category in wanted
        if (
            not relevant
            and item.category != "preference"
            and not lexical
            and not matches.get(index)
        ):
            if not lexical_relevance(question, DESCRIPTIONS.get(item.category, "")):
                continue
        score = 3 * lexical + matches.get(index, 0) + 0.45 * relevant + 0.25 * (item.scene == scene)
        score += 0.15 * bool(item.scope) + 0.1 * (item.basis != "inferred")
        ranked.append((score, item))
    ranked.sort(key=lambda p: (p[0], p[1].updated), reverse=True)
    return core + [item for _, item in ranked[:5]]
