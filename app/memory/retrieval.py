"""只给本轮有权使用或请求授权的记录排序。FTS 索引仅在内存中存活一轮。"""

import sqlite3
from contextlib import closing

from app.db.portrait import STYLES
from app.memory.vendor.deermem_relevance import build_idf, lexical_relevance, tokenize

# 维度的检索文本，不是判断用户意图的路由。
DESCRIPTIONS = {
    "interest": "兴趣 爱好 兴致",
    "goal": "目标 志向",
    "skill": "能力 技能 基础",
    "habit": "习惯",
}


def bm25(query, corpus):
    terms = list(dict.fromkeys(tokenize(query)))[:64]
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
    """语义维度拓宽跨场景候选。协作习惯只在同场景适配，当前要求和例外优先。"""
    scene = plan.scene if plan else None
    signals = plan.signals if plan else ()
    skip = {s.category for s in signals if s.category != "preference"}
    overrides = {
        STYLES[s.value][0] for s in signals if s.category == "preference" and s.value in STYLES
    }
    # 回答长度与讲解顺序相互独立。亲自动手、只给提示等指示优先于代写与顺序。
    if overrides & {"author", "teaching"}:
        overrides.add("order")
    if any(s.value in ("hands_on", "hint_first") for s in signals):
        overrides.update({"author", "teaching"})
    wanted = set(plan.use) if plan else set()
    query = question[:1024] + (" " + " ".join(plan.keywords) if plan else "")
    pool = []
    core = []
    for item in items:
        if item.slot in exclude or item.category in skip or item.access == "local":
            continue
        if item.category == "preference" and (item.scene != scene or item.slot in overrides):
            continue
        if item.access == "core":
            core.append(item)
        elif plan and item.kind == "portrait":
            pool.append(item)
    core.sort(key=lambda x: x.updated, reverse=True)
    corpus = [tokenize(i.value) for i in pool]
    idf = build_idf(corpus)
    matches = bm25(query, corpus)
    ranked = []
    for index, item in enumerate(pool):
        lexical = lexical_relevance(query, item.value, idf=idf)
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
