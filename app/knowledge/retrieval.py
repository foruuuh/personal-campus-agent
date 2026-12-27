"""片段打分、页面去重与倒数排名融合。两路都以同一份指南快照为准。"""

import sqlite3
from dataclasses import dataclass

from app.knowledge.catalog import CATALOG, SECTION_BREAK
from app.memory.vendor.deermem_relevance import build_idf, lexical_relevance

RRF_K = 60
FUSION_DEPTH = 4
MAX_SECTIONS = 3


@dataclass(frozen=True, slots=True)
class Segment:
    key: int
    code: str
    updated: str | None
    body: str
    terms: list[str]

    @property
    def document(self) -> str:
        guide = CATALOG[self.code]
        return f"{guide.heading(self.body)}\n{self.body}"


def segments(db: sqlite3.Connection) -> list[Segment]:
    rows = db.execute(
        "SELECT rowid, code, updated, body, heading, tokens FROM passages ORDER BY rowid"
    )
    result = [
        Segment(key, code, updated, body, (heading + " " + tokens).split())
        for key, code, updated, body, heading, tokens in rows
    ]
    if not result or {row.code for row in result} != CATALOG.keys():
        raise ValueError("本机指南与当前清单不一致，请运行 sync 更新公开指南")
    return result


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
    idf = build_idf([row.terms for row in rows])
    scores = {}
    for row in rows:
        overlap = lexical_relevance(
            " ".join(terms), row.body, idf=idf, query_tokens=terms, content_tokens=row.terms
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


def rank_pages(
    rows: list[Segment], lexical: dict[int, float], dense: dict[int, float], limit: int
) -> list[RankedPage]:
    # 每路多留候选参与融合，返回名额由调用方控制。limit=1 不改变默认头名。
    depth = max(FUSION_DEPTH, limit)
    sparse = best_pages(rows, lexical, depth)
    if not dense:
        return [RankedPage(h.segment, i, None, None, None) for i, h in enumerate(sparse, 1)]
    semantic = best_pages(rows, dense, depth)
    left = {h.segment.code: i for i, h in enumerate(sparse, 1)}
    right = {h.segment.code: i for i, h in enumerate(semantic, 1)}
    result = []
    for code in left.keys() | right.keys():
        a, b = left.get(code), right.get(code)
        score = sum(1 / (RRF_K + r) for r in (a, b) if r is not None)
        # 若同一页命中了不同段落，选择排名更靠前的片段，同名次优先精确词项。
        if a is not None and (b is None or a <= b):
            segment = sparse[a - 1].segment
        else:
            segment = semantic[right[code] - 1].segment
        result.append(RankedPage(segment, a, b, semantic[b - 1].score if b else None, score))
    # 等分时用语义名次，避免页面编号决定相关性。
    return sorted(result, key=lambda page: (-(page.rrf or 0), page.vector_rank or depth + 1))


def evidence_text(
    hit: Segment, page: list[Segment], lexical: dict[int, float], dense: dict[int, float]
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
        if len(SECTION_BREAK.join([*selected, item.body])) <= 700:
            selected.append(item.body)
        if len(selected) == MAX_SECTIONS:
            break
    return SECTION_BREAK.join(selected)
