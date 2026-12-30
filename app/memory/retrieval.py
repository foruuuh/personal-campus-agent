"""只给本轮有权使用或请求授权的记录排序。FTS 索引仅在内存中存活一轮。"""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Iterable
from contextlib import closing
from itertools import chain, islice
from typing import TYPE_CHECKING

from app.db.portrait import CATEGORIES, SCENES
from app.knowledge import embedding
from app.memory.vendor.deermem_relevance import build_idf, lexical_relevance, tokenize

if TYPE_CHECKING:
    from app.memory.store import MemoryItem

# 私人记忆只在当前调用内编码。优先覆盖强词项匹配，至少给近期记录留一半名额。
DENSE_LIMIT = 24
# BGE-small-zh-v1.5 的余弦分数，只用作检索证据，不代表事实的可信度。
MIN_COSINE = 0.49
AUTO_COSINE = 0.55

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


def _excerpt(text: str) -> str:
    # 给 BGE 检索指令和分词留出余量。长记录同时保留开头的主题和末尾的结论。
    return text if len(text) <= 384 else text[:192] + "…" + text[-191:]


def _document(item: MemoryItem) -> str:
    # 短画像往往只有“让我自己动手”这样的值。把已知维度和场景一起建索引，
    # 避免跨场景同值合并。模型可见的原始内容和归档不变。
    if item.kind == "portrait" and item.category in CATEGORIES:
        return f"{CATEGORIES[item.category]} · {SCENES.get(item.scene, item.scene)} · {item.value}"
    return item.value


def _similarity(query, documents, sparse):
    from app.knowledge.index import index_path

    recent = range(min(DENSE_LIMIT, len(documents)))
    candidates = dict.fromkeys(chain(islice(sparse, DENSE_LIMIT // 2), recent))
    try:
        encoder = embedding.encoder(index_path())
        vector = encoder.encode(_excerpt(query), query=True)
        scores = {}
        for i in islice(candidates, DENSE_LIMIT):
            cosine = float(vector @ encoder.encode(_excerpt(documents[i])))
            if math.isfinite(cosine):
                scores[i] = cosine
        return scores
    except embedding.VectorUnavailable:
        return {}


def _ranks(scores):
    return {key: rank for rank, key in enumerate(sorted(scores, key=scores.get, reverse=True), 1)}


def rank_related(
    items: Iterable[MemoryItem],
    query: str,
    *,
    limit: int = 5,
    automatic: bool = False,
    rerank: bool = False,
) -> list[MemoryItem]:
    """对调用方按账号、范围、有效期与授权筛过的记录排序，允许没有命中。

    显式查找重召回，自动注入重精度。只复用指南的本地模型和排名算法，
    私人文本、词表和向量均不写入指南库，也不在进程中缓存。
    """
    from app.knowledge.retrieval import rrf_score

    query = query[:1024].strip().casefold()
    terms = tokenize(query)
    if limit <= 0 or not terms or (automatic and len(query) < 2):
        return []
    latest = {}
    for item in items:
        if item.access not in ("ask", "adapt") or item.basis == "pending" or item.kind == "claim":
            continue
        key = " ".join(_document(item).casefold().split())
        if key and (key not in latest or item.updated > latest[key].updated):
            latest[key] = item
    pool = sorted(latest.values(), key=lambda item: item.updated, reverse=True)
    if not pool:
        return []

    # 覆盖标题、日期和最长 500 字的正文，原因常在记录末尾。
    documents = [_document(item) for item in pool]
    corpus = [tokenize(text, limit=640) for text in documents]
    idf = build_idf(corpus)
    hits = bm25(terms, corpus)
    sparse = {}
    for i, text in enumerate(documents):
        match = lexical_relevance(
            query, text, idf=idf, query_tokens=terms, content_tokens=corpus[i]
        )
        if match:
            sparse[i] = match + 0.2 * hits.get(i, 0)
    words = _ranks(sparse)
    cosine = _similarity(query, documents, words)
    # 有语义精排时由模型判断最终相关性。短画像或间接提问的分数可能偏低，
    # 对这些候选保留稠密检索的相对名次，跨领域弱关联不会直接送进主对话。
    vectors = _ranks(
        cosine if rerank else {i: score for i, score in cosine.items() if score >= MIN_COSINE}
    )
    # RRF 衡量名次。单条无关记录也能排第一，因此单独检查自动召回的依据。
    candidates = {}
    query_terms = set(terms)
    for i in words.keys() | vectors.keys():
        # 中文二元词相互重叠，按不同字符计，避免三字口头语产生两个独立命中。
        common = query_terms.intersection(corpus[i])
        covered = len(set("".join(common))) >= 4
        text = pool[i].value.strip().casefold()
        exact = query in text or (len(text) >= 2 and text in query)
        if not exact:
            if automatic and not covered and cosine.get(i, 0) < AUTO_COSINE:
                continue
            if i in cosine and i not in vectors and (automatic or not covered):
                continue
        candidates[i] = rrf_score(words.get(i), vectors.get(i))

    # 在相近的融合分数间优先保留互补内容，避免多次转述同一段经历挤占预算。
    remaining = sorted(candidates, key=lambda i: (-candidates[i], -cosine.get(i, 0), i))[
        : max(DENSE_LIMIT, limit)
    ]
    tokens = {i: set(corpus[i]) for i in remaining}
    selected = []
    while remaining and len(selected) < limit:
        best = max(remaining, key=candidates.get)
        selected.append(pool[best])
        remaining.remove(best)
        for i in remaining:
            overlap = len(tokens[best] & tokens[i]) / max(1, len(tokens[best] | tokens[i]))
            candidates[i] *= 1 - 0.25 * overlap
    return selected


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
