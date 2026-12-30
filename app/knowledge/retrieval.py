"""片段打分、页面去重与倒数排名融合。两路都以同一份指南快照为准。"""

import math
import sqlite3
from dataclasses import dataclass, replace
from functools import lru_cache
from itertools import groupby
from pathlib import Path
from unicodedata import normalize

from app.knowledge import rerank
from app.knowledge.catalog import CATALOG, SECTION_BREAK
from app.knowledge.embedding import VectorUnavailable
from app.memory.vendor.deermem_relevance import build_idf, iter_fallback_tokens, lexical_relevance

RRF_K = 60
FUSION_DEPTH = 6
DEFAULT_LIMIT = 5
ENTRY_WEIGHT = 0.65
MAX_SECTIONS = 3
# 与当前固定的 BGE 版本一起评测。logit 是相关性信号，不能当作事实置信度。
RERANK_POOL = 8
MIN_LOGIT = -2.0
COSINE_SCALE = 10.0
TOP_P = 0.90


def rrf_score(*ranks: int | None) -> float:
    """融合各检索器从 1 开始的名次，取平滑后的倒数求和，缺席的通道不投票。"""
    return sum(1 / (RRF_K + rank) for rank in ranks if rank is not None)


@dataclass(frozen=True, slots=True)
class Segment:
    key: int
    code: str
    updated: str | None
    body: str
    terms: tuple[str, ...]

    @property
    def document(self) -> str:
        guide = CATALOG[self.code]
        return f"{guide.heading(self.body)}\n{self.body}"


def segments(db: sqlite3.Connection, codes=()) -> list[Segment]:
    sql = "SELECT rowid, code, updated, body, heading, tokens FROM passages"
    if codes:
        sql += " WHERE code IN (" + ",".join("?" for _ in codes) + ")"
    rows = db.execute(sql + " ORDER BY rowid", codes)
    result = list(_decode(tuple(rows))) if not codes else list(_unpack(rows))
    if not codes and (not result or {row.code for row in result} != CATALOG.keys()):
        raise ValueError("本机指南与当前清单不一致，请运行 sync 更新公开指南")
    return result


def _unpack(rows):
    return (
        Segment(key, code, updated, body, tuple((heading + " " + tokens).split()))
        for key, code, updated, body, heading, tokens in rows
    )


@lru_cache(maxsize=1)
def _decode(rows: tuple) -> tuple[Segment, ...]:
    """按本次 SQLite 读事务的原始行复用分词，不持有连接、用户查询或模型。"""
    return tuple(_unpack(rows))


@lru_cache(maxsize=1)
def _sparse_index(rows: tuple[Segment, ...]):
    # 与 DeerMem 的前缀匹配语义保持一致。较长的词按前四个字符找候选，再精确核对。
    postings = {}
    for row in rows:
        for term in set(row.terms):
            postings.setdefault(term[:4], []).append(row)
    return build_idf([row.terms for row in rows]), postings


def lexical_scores(db, rows: list[Segment], terms: list[str]) -> dict[int, float]:
    """保留 01.1 的词项打分。SQLite bm25 越小越好，转成倒数名次后与覆盖度相加。"""
    if not terms:
        return {}
    ranks = {}
    if (
        db.execute("SELECT name FROM sqlite_master WHERE name='terms'").fetchone()
        and db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]
    ):
        query = " OR ".join(f'"{term}"' for term in terms)
        hits = db.execute(
            "SELECT rowid FROM terms WHERE terms MATCH ? ORDER BY bm25(terms, 2.0, 1.0), rowid",
            (query,),
        )
        ranks = {key: 1 / i for i, (key,) in enumerate(hits, start=1)}
    idf, postings = _sparse_index(tuple(rows))
    query = " ".join(terms)
    candidates = {row.key for term in terms for row in postings.get(term[:4], ())}
    scores = {}
    for row in rows:
        if row.key not in candidates and row.key not in ranks:
            body = row.body.casefold()
            if query not in body and body not in query:
                continue
        overlap = lexical_relevance(
            query, row.body, idf=idf, query_tokens=terms, content_tokens=row.terms
        )
        score = overlap + ranks.get(row.key, 0) * 0.2
        if score:
            scores[row.key] = score
    return scores


@dataclass(frozen=True, slots=True)
class Hit:
    segment: Segment
    score: float


def best_pages(rows: list[Segment], scores: dict[int, float], depth: int) -> list[Hit]:
    """每页每路仅计一次，避免长文档凭片段数量占满候选。"""
    best = {}
    for row in rows:
        if row.key not in scores:
            continue
        score = scores[row.key]
        if row.code not in best or score > best[row.code].score:
            best[row.code] = Hit(row, score)
    return sorted(best.values(), key=lambda hit: -hit.score)[:depth]


@dataclass(frozen=True, slots=True)
class RankedPage:
    segment: Segment
    lexical_rank: int | None
    vector_rank: int | None
    cosine: float | None
    rrf: float | None
    logit: float | None = None
    scope_match: float = 0.0

    @property
    def relevance(self) -> float:
        """在交叉编码器分数上保留双路一致性和向量相似度，避免覆盖检索信号。"""
        prior = self.rrf * (RRF_K + 1) if self.rrf else 1.0
        if CATALOG[self.segment.code].kind == "entry":
            prior *= ENTRY_WEIGHT
        return (
            (self.logit or 0)
            + COSINE_SCALE * (self.cosine or 0)
            + math.log(prior)
            + self.scope_match
        )


def rank_pages(
    rows: list[Segment], lexical: dict[int, float], dense: dict[int, float], limit: int
) -> list[RankedPage]:
    # 每路多留候选参与融合，返回名额由调用方控制。limit=1 不改变默认头名。
    depth = max(FUSION_DEPTH, limit)
    # 导航标题短，BM25 和语义相关度易偏高。降低其先验权重，保留精确命中的入口。
    entries = {r.key for r in rows if r.code in CATALOG and CATALOG[r.code].kind == "entry"}

    def weighted(scores):
        return {
            k: value - abs(value) * (1 - ENTRY_WEIGHT) if k in entries else value
            for k, value in scores.items()
        }

    sparse = best_pages(rows, weighted(lexical), depth)
    if not dense:
        return [RankedPage(h.segment, i, None, None, None) for i, h in enumerate(sparse, 1)]
    semantic = best_pages(rows, weighted(dense), depth)
    cosine = {h.segment.code: h.score for h in best_pages(rows, dense, len(rows))}
    left = {h.segment.code: i for i, h in enumerate(sparse, 1)}
    right = {h.segment.code: i for i, h in enumerate(semantic, 1)}
    result = []
    for code in left.keys() | right.keys():
        a, b = left.get(code), right.get(code)
        score = rrf_score(a, b)
        # 若同一页命中了不同段落，选择排名更靠前的片段，同名次优先精确词项。
        if a is not None and (b is None or a <= b):
            segment = sparse[a - 1].segment
        else:
            segment = semantic[right[code] - 1].segment
        result.append(RankedPage(segment, a, b, cosine.get(code), score))
    # 等分时用语义名次，避免页面编号决定相关性。
    return sorted(result, key=lambda page: (-(page.rrf or 0), page.vector_rank or depth + 1))


def _scope_bonus(query: str, pool: list[RankedPage]) -> list[float]:
    """仅给能区分候选的身份、机构和年度词加分，保留别称与跨身份问题的语义召回。"""
    terms = set(iter_fallback_tokens(normalize("NFKC", query).casefold()))
    matches = []
    for hit in pool:
        scope = normalize("NFKC", CATALOG[hit.segment.code].scope).casefold()
        matches.append(terms.intersection(iter_fallback_tokens(scope)))
    common = set.intersection(*matches)
    return [math.log1p(len(m - common)) for m in matches]


def _shortlist(ranking: list[RankedPage], path: Path, query: str):
    pool = ranking[:RERANK_POOL]
    documents = []
    for hit in pool:
        guide = CATALOG[hit.segment.code]
        # 先对页面主题及范围打分，长页里偶然命中的单段可能不代表页面用途。
        # 摘要只参与排序。给模型的证据仍来自该页索引中的原段落。
        documents.append(f"深圳大学 {guide.heading(hit.segment.body)}\n{guide.summary[:100]}")
    scores = rerank.score(path, query, documents)
    scored = [
        replace(h, logit=s, scope_match=b)
        for h, s, b in zip(pool, scores, _scope_bonus(query, pool), strict=True)
    ]
    scored.sort(key=lambda h: -h.relevance)
    eligible = [h for h in scored if h.logit >= MIN_LOGIT]
    # 绝对门槛允许零结果。再对入围页做稳定 softmax，保留累计权重足够的最短前缀。
    selected = []
    if eligible:
        weights = [math.exp(h.relevance - eligible[0].relevance) for h in eligible]
        remaining = TOP_P * sum(weights)
        for hit, weight in zip(eligible, weights, strict=True):
            selected.append(hit)
            remaining -= weight
            if remaining <= 0:
                break
    return scored + ranking[len(pool) :], selected, ""


def select_pages(
    ranking: list[RankedPage], lexical: dict[int, float], query: str, path: Path | None
) -> tuple[list[RankedPage], list[RankedPage], str]:
    """排序和入选分开。RRF 只有名次，无法单独判断所有文档都不相关的情况。"""
    if not ranking:
        return [], [], ""
    note = ""
    if query and path:
        try:
            return _shortlist(ranking, path, query)
        except VectorUnavailable as exc:
            note = str(exc)
    if ranking[0].rrf is not None:
        # 无交叉编码器时，使用本版 BGE 的余弦值，保留与首批结果接近的证据。
        best = max((h.cosine or 0.0) for h in ranking)
        floor = max(0.49, best - 0.10)
        selected = [h for h in ranking if h.cosine is not None and h.cosine >= floor]
    else:
        # 仅词项索引时以同一问题的最强匹配为基准。
        floor = lexical[ranking[0].segment.key] * 0.65
        selected = [h for h in ranking if lexical[h.segment.key] >= floor]
    return ranking, selected, note


def evidence_text(
    hit: Segment,
    page: list[Segment],
    lexical: dict[int, float],
    dense: dict[int, float],
    *,
    max_chars: int = 700,
) -> str:
    """短页保留全文。长页在页内选出互补条款，原子段落不截断。"""
    full = SECTION_BREAK.join(item.body for item in page)
    if len(full) <= 500:
        return full

    # 页面只占一个名额。同页中，一个片段可能给出手续，另一个写着适用身份。
    votes = {}
    leaders = set()
    for scores in (lexical, dense):
        candidates = (item for item in page if item.key in scores)
        ordered = sorted(candidates, key=lambda item: -scores[item.key])
        for rank, item in enumerate(ordered[:MAX_SECTIONS], 1):
            if rank == 1:
                leaders.add(item.key)
            votes[item.key] = votes.get(item.key, 0.0) + 1 / (RRF_K + rank)
    selected = [hit.body]
    # 两路各自最相关的片段优先，避免在两路都排第二的段落挤掉其中一个首选。
    for item in sorted(page, key=lambda row: (row.key not in leaders, -votes.get(row.key, 0.0))):
        if item.key == hit.key or item.key not in votes:
            continue
        if len(SECTION_BREAK.join([*selected, item.body])) <= max_chars:
            selected.append(item.body)
        if len(selected) == MAX_SECTIONS:
            break
    return SECTION_BREAK.join(selected)


def section_text(
    page: list[Segment],
    scores: dict[int, float],
    *,
    anchor: Segment | None = None,
    relevance: dict[int, float] | None = None,
    max_chars: int = 1800,
) -> str:
    """按标题聚合相邻片段。保留命中段和跨章节的关键依据，再按相关性向两侧扩展。"""

    def heading(row):
        title, sep, _ = row.body.partition("\n")
        return title if sep else row.key

    sections = [list(group) for _, group in groupby(page, heading)]

    def importance(section):
        # 最相关的单条也可以命中。其余段落只用来打破平分。
        best = sorted((scores.get(row.key, 0) for row in section), reverse=True)
        return best[0], sum(best[1:2])

    if not sections:
        return ""
    sections.sort(key=importance, reverse=True)
    selected = set()
    remaining = max_chars

    def include(row):
        nonlocal remaining
        if row.key in selected:
            return True
        cost = len(row.body) + (len(SECTION_BREAK) if selected else 0)
        if cost > remaining and selected:
            return False
        selected.add(row.key)
        remaining -= cost
        return True

    if anchor is not None:
        include(anchor)
    include(max(sections[0], key=lambda r: scores.get(r.key, 0)))
    if relevance:
        # 每个次级章节只预留一个中心段，且要求在这份文档中具有较高代表性。
        centers = [max(s, key=lambda r: relevance.get(r.key, 0)) for s in sections[1:]]
        peak = max(relevance.values())
        if peak:
            centers.sort(key=lambda r: relevance.get(r.key, 0), reverse=True)
            for row in centers[: MAX_SECTIONS - 1]:
                if relevance.get(row.key, 0) >= 0.75 * peak:
                    include(row)
    for section in sections:
        if selected and not importance(section)[0]:
            break
        center = max(range(len(section)), key=lambda i: scores.get(section[i].key, 0))
        # 过长章节从最相关段向两侧扩展，原子段落不可截断，最终恢复原文顺序。
        for i in sorted(range(len(section)), key=lambda i: abs(i - center)):
            if not include(section[i]):
                return SECTION_BREAK.join(row.body for row in page if row.key in selected)
    return SECTION_BREAK.join(row.body for row in page if row.key in selected)
