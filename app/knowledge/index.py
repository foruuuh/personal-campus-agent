"""与个人资料分开的公开指南索引。首次离线使用时只在内存中索引随包摘要。"""

import hashlib
import json
import logging
import os
import re
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path

from app.db.database import database_path
from app.knowledge import vectors
from app.knowledge.catalog import CATALOG, SECTION_BREAK, Document, Guide, bundled
from app.knowledge.embedding import VectorUnavailable
from app.knowledge.retrieval import (
    DEFAULT_LIMIT,
    RankedPage,
    evidence_text,
    lexical_scores,
    rank_pages,
    section_text,
    segments,
    select_pages,
)
from app.memory.vendor.deermem_relevance import build_idf, iter_fallback_tokens, lexical_relevance

logger = logging.getLogger("campus.trace")
VERSION = 2


def index_path() -> Path:
    override = os.getenv("CAMPUS_KNOWLEDGE_PATH")
    if override:
        return Path(override).expanduser().resolve()
    return database_path().parent / "knowledge" / "guides.sqlite3"


@dataclass(frozen=True, slots=True)
class Passage:
    code: str
    updated: str | None
    text: str
    synced_at: str | None = None


@dataclass(frozen=True, slots=True)
class Matches:
    passages: tuple[Passage, ...]
    synced_at: str | None
    ranking: tuple[RankedPage, ...] = field(default=(), repr=False, compare=False)
    vector_note: str = field(default="", compare=False)
    rerank_note: str = field(default="", compare=False)

    @property
    def hybrid(self) -> bool:
        return bool(self.ranking and self.ranking[0].rrf is not None)


def _tokens(text: str) -> list[str]:
    # 在现有双字切分上保留连续三字，减少两个短词偶然相同的影响。
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms = list(iter_fallback_tokens(normalized))
    terms.extend(re.findall(r"(?=([\u3400-\u9fff]{3}))", normalized))
    return terms


def _signature(code: str) -> str:
    return _guide_signature(CATALOG[code])


@lru_cache(maxsize=1024)
def _guide_signature(guide: Guide) -> str:
    # 不能将旧 URL 的文本归给新来源。清单修改仅使该页缓存失效。
    data = json.dumps(asdict(guide), sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(data.encode()).hexdigest()


def _schema(db):
    db.execute("CREATE TABLE IF NOT EXISTS guide_meta(version INTEGER, synced_at TEXT)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS passages(code TEXT, updated TEXT, body TEXT, "
        "heading TEXT, tokens TEXT)"
    )
    db.execute("CREATE INDEX IF NOT EXISTS passage_code ON passages(code)")
    db.execute(
        "CREATE TABLE IF NOT EXISTS guide_sources(code TEXT PRIMARY KEY, "
        "signature TEXT NOT NULL, synced_at TEXT, etag TEXT, modified TEXT)"
    )
    if db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(heading, tokens)")
        return True
    return False


def _remove(db, code, fts):
    if fts:
        db.execute(
            "DELETE FROM terms WHERE rowid IN (SELECT rowid FROM passages WHERE code=?)", (code,)
        )
    db.execute("DELETE FROM passages WHERE code=?", (code,))
    db.execute("DELETE FROM guide_sources WHERE code=?", (code,))


def _store(db, doc, stamp, fts, validators=(None, None)):
    guide = CATALOG[doc.code]
    if not doc.sections or any(not s.strip() or len(s) > 700 for s in doc.sections):
        raise ValueError(f"{doc.code} 指南段落为空或过长")
    if guide.kind == "entry" and doc.sections != (guide.summary,):
        raise ValueError("导航入口不能写入政策正文")
    for text in doc.sections:
        heading = " ".join(_tokens(guide.heading(text)))
        terms = " ".join(_tokens(text))
        key = db.execute(
            "INSERT INTO passages VALUES (?,?,?,?,?)", (doc.code, doc.updated, text, heading, terms)
        ).lastrowid
        if fts:
            db.execute(
                "INSERT INTO terms(rowid,heading,tokens) VALUES (?,?,?)", (key, heading, terms)
            )
    db.execute(
        "INSERT INTO guide_sources VALUES (?,?,?,?,?)",
        (doc.code, _signature(doc.code), stamp, *validators),
    )


def _stamp(db, stamp):
    db.execute("DELETE FROM guide_meta")
    db.execute("INSERT INTO guide_meta VALUES (?,?)", (VERSION, stamp))


def _build(db: sqlite3.Connection, documents: tuple[Document, ...], stamp: str | None):
    if len(documents) != len(CATALOG) or {d.code for d in documents} != CATALOG.keys():
        raise ValueError("指南清单不完整")
    fts = _schema(db)
    db.execute("DELETE FROM passages")
    db.execute("DELETE FROM guide_sources")
    if fts:
        db.execute("DELETE FROM terms")
    for doc in documents:
        source_time = stamp if CATALOG[doc.code].parser not in {"reviewed", "none"} else None
        _store(db, doc, source_time, fts)
    _stamp(db, stamp)


def _reconcile(db):
    """保留已核实的未变来源，新增或换版的资料先使用本版摘要。"""
    fts = _schema(db)
    meta = db.execute("SELECT version, synced_at FROM guide_meta").fetchone()
    if not meta or meta[0] == 1:
        # 原版只有图书馆。保留已同步的分段，重新生成对应索引和来源记录。
        legacy = {}
        if meta and meta[1]:
            for code, updated, body in db.execute(
                "SELECT code,updated,body FROM passages ORDER BY rowid"
            ):
                if code in CATALOG and CATALOG[code].parser == "library":
                    legacy.setdefault(code, []).append((updated, body))
        _build(db, bundled(), None)
        for code, lines in legacy.items():
            _remove(db, code, fts)
            _store(db, Document(code, lines[0][0], tuple(s for _, s in lines)), meta[1], fts)
        if legacy:
            _stamp(db, meta[1])
        return fts
    _check_version(db)
    existing = dict(db.execute("SELECT code,signature FROM guide_sources"))
    present = {c for (c,) in db.execute("SELECT DISTINCT code FROM passages")}
    for code in (existing.keys() | present) - CATALOG.keys():
        _remove(db, code, fts)
    for doc in bundled():
        if doc.code not in present or existing.get(doc.code) != _signature(doc.code):
            _remove(db, doc.code, fts)
            _store(db, doc, None, fts)
    return fts


@contextmanager
def _writer(path: Path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "guide_meta" not in tables:
            raise ValueError("目标不是校园知识库，已停止写入")
        yield db


def publish(documents: tuple[Document, ...], path: Path | None = None) -> None:
    """以前建过向量时增量更新。缺少可选模型时正文仍可发布，旧向量按内容校验。"""
    path = path or index_path()
    with _writer(path) as db:
        _build(db, documents, datetime.now(UTC).isoformat(timespec="seconds"))
        _refresh_vectors(db, path)


def _refresh_vectors(db, path):
    if vectors.enabled(db):
        try:
            vectors.build(db, path, segments(db))
        except VectorUnavailable as exc:
            logger.warning("[Knowledge] 本次只更新词项索引。%s", exc)


def build_vectors(path: Path | None = None) -> vectors.VectorBuild:
    """未同步时用当前版本的内置摘要，不伪造同步时间。"""
    path = path or index_path()
    with _writer(path) as db:
        _reconcile(db)
        return vectors.build(db, path, segments(db))


def _check_version(db: sqlite3.Connection):
    meta = db.execute("SELECT version,synced_at FROM guide_meta").fetchone()
    if not meta or meta[0] != VERSION:
        raise ValueError("索引版本需要更新")
    return meta


@lru_cache(maxsize=1)
def _catalog_idf(guides):
    # 目录里出现过的词可再用跨文档 IDF 区分。未见过的跨词切片只用本页 IDF。
    return build_idf([_tokens(f"{g.title} {g.summary}") for g in guides])


@lru_cache(maxsize=64)
def _page_features(texts, summary):
    """只缓存公开原文特征，不缓存用户提问。变更正文或摘要自动失效。"""
    bodies = [_tokens(text) for text in texts]
    idf = build_idf(bodies)
    words = _tokens(summary)
    priors = [
        lexical_relevance(summary, text, idf=idf, query_tokens=words, content_tokens=tokens)
        for text, tokens in zip(texts, bodies, strict=True)
    ]
    return bodies, idf, priors


def _page_scores(page, terms):
    """只比较正文。摘要参与章节权重，不进入交付的原文。"""
    guide = CATALOG[page[0].code]
    bodies, local_idf, priors = _page_features(tuple(r.body for r in page), guide.summary)
    # 已确定文档后，标题词无助于区分章节。优先比较剩余词，只有概括性问题才依赖摘要。
    title_terms = set(_tokens(f"{guide.title} {guide.scope}"))
    focused = [term for term in terms if term not in title_terms] or terms
    global_idf = _catalog_idf(tuple(CATALOG.values()))
    idf = {t: local_idf[t] * global_idf.get(t, 1.0) for t in focused if t in local_idf}
    scores = {}
    query = " ".join(focused)
    for row, tokens, prior in zip(page, bodies, priors, strict=True):
        match = lexical_relevance(
            query, row.body, idf=idf, query_tokens=focused, content_tokens=tokens
        )
        if match:
            title, sep, _ = row.body.partition("\n")
            if guide.parser == "public" and sep:
                match += lexical_relevance(
                    query, title, idf=idf, query_tokens=focused, content_tokens=_tokens(title)
                )
            scores[row.key] = match + 0.3 * prior
    return scores or {row.key: prior for row, prior in zip(page, priors, strict=True)}


def _public_excerpt(page, terms, *, anchor=None, overview=False):
    scores = _page_scores(page, terms)
    guide = CATALOG[page[0].code]
    _, _, priors = _page_features(tuple(r.body for r in page), guide.summary)
    if overview and any(priors):
        # 概览对整页做排序。全库命中段可能只是一句欢迎语，不能代表办事流程。
        centers = {r.key: p for r, p in zip(page, priors, strict=True)}
        return section_text(page, centers, relevance=centers)
    # 一页可能把办理程序和适用条件分开写。用摘要定位相关章节，仍只交付原文。
    relevance = {r.key: p for r, p in zip(page, priors, strict=True) if r.key in scores}
    return section_text(page, scores, anchor=anchor, relevance=relevance)


def _read(
    db: sqlite3.Connection,
    *,
    terms=(),
    query="",
    path=None,
    limit=DEFAULT_LIMIT,
    codes=(),
    overview=False,
) -> Matches:
    _check_version(db)
    stamps = {
        c: ts
        for c, sig, ts in db.execute("SELECT code, signature, synced_at FROM guide_sources")
        if c in CATALOG and sig == _signature(c)
    }
    if stamps.keys() != CATALOG.keys():
        # 版本升级时不能丢失未变的同步正文。仅协调内存副本，落盘仍需显式同步。
        with closing(sqlite3.connect(":memory:")) as snapshot:
            db.backup(snapshot)
            _reconcile(snapshot)
            return _read(
                snapshot,
                terms=terms,
                query=query,
                path=path,
                limit=limit,
                codes=codes,
                overview=overview,
            )
    # 定向补读不需要加载全库分词、BM25、向量或重排模型。
    rows = segments(db, tuple(dict.fromkeys(codes)))
    pages = {}
    for row in rows:
        pages.setdefault(row.code, []).append(row)
    if codes:
        # 复核只重读上轮明确引用的页面。长页不能因为超过单次召回的字数就被丢弃。
        passages = []
        for code in dict.fromkeys(codes):
            if code in pages:
                page = pages[code]
                text = SECTION_BREAK.join(row.body for row in page)
                if query and len(text) > 700:
                    if CATALOG[code].parser == "public":
                        text = _public_excerpt(page, terms, overview=overview)
                    else:
                        scores = _page_scores(page, terms)
                        best = max(page, key=lambda r: scores.get(r.key, 0))
                        text = evidence_text(best, page, scores, {})
                passages.append(Passage(code, page[0].updated, text, stamps[code]))
        return Matches(tuple(passages), _common_stamp(passages))
    lexical = lexical_scores(db, rows, terms)
    dense = {}
    note = ""
    if query and path:
        try:
            dense = vectors.vector_scores(db, path, rows, query)
        except VectorUnavailable as exc:
            note = str(exc)
        except sqlite3.Error:
            note = "向量表不可用"
    ranking = rank_pages(rows, lexical, dense, limit)
    ranking, selected, rerank_note = select_pages(ranking, lexical, query, path)
    result = []
    for hit in selected[:limit]:
        row = hit.segment
        page = pages[row.code]
        if len(page) > 1 and CATALOG[row.code].parser == "public":
            body = _public_excerpt(page, terms, anchor=row, overview=overview)
        else:
            body = evidence_text(row, page, lexical, dense)
        result.append(Passage(row.code, row.updated, body, stamps[row.code]))
    return Matches(tuple(result), _common_stamp(result), tuple(ranking), note, rerank_note)


def _common_stamp(passages):
    stamps = {p.synced_at for p in passages}
    return stamps.pop() if len(stamps) == 1 else None


def _lookup(path=None, **options) -> Matches:
    path = path or index_path()
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                return _read(db, path=path, **options)
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning("[Knowledge] 本机索引不可用，改用随包摘要。")
    with closing(sqlite3.connect(":memory:")) as db:
        _build(db, bundled(), None)
        return _read(db, path=path, **options)


def search(
    query: str,
    *,
    limit: int = DEFAULT_LIMIT,
    path: Path | None = None,
    hybrid: bool = True,
    overview: bool = False,
) -> Matches:
    common = set(_tokens("深圳大学"))
    terms = [t for t in dict.fromkeys(_tokens(query)) if t not in common][:64]
    if not terms or limit <= 0:
        return Matches((), None)
    return _lookup(path, terms=terms, query=query if hybrid else "", limit=limit, overview=overview)


def reread(codes: tuple[str, ...], query: str = "", *, overview: bool = False) -> Matches:
    """按上轮引用重新从当前索引取依据，历史答案本身不能证明条款。"""
    return (
        _lookup(codes=codes, query=query, terms=_tokens(query)[:64], overview=overview)
        if codes
        else Matches((), None)
    )


def source_cache(path: Path) -> dict[str, tuple[str | None, str | None]]:
    """仅向相同清单版本的已同步页面发送缓存验证标识。"""
    if not path.is_file():
        return {}
    with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "guide_meta" not in tables:
            raise ValueError("目标不是校园知识库")
        if "guide_sources" not in tables:
            return {}
        return {
            c: (etag, modified)
            for c, sig, etag, modified in db.execute(
                "SELECT code,signature,etag,modified FROM guide_sources WHERE synced_at IS NOT NULL "
                "AND EXISTS(SELECT 1 FROM passages WHERE passages.code=guide_sources.code)"
            )
            if c in CATALOG and sig == _signature(c)
        }


def apply_changes(
    changes: dict[str, tuple[Document, str | None, str | None] | None],
    path: Path,
    *,
    rejected: dict[str, str] | None = None,
) -> int:
    """None 代表服务器返回 304。缺席的来源不推进核验时间。"""
    stamp = datetime.now(UTC).isoformat(timespec="seconds")
    changed = 0
    with _writer(path) as db:
        fts = _reconcile(db)
        for code, update in changes.items():
            if CATALOG[code].parser not in {"library", "pdf", "public"}:
                raise ValueError("不支持自动更新的来源")
            if update is None:
                cursor = db.execute(
                    "UPDATE guide_sources SET synced_at=? WHERE code=? AND synced_at IS NOT NULL",
                    (stamp, code),
                )
                if not cursor.rowcount:
                    raise ValueError("本地正文与返回的缓存状态不一致")
                continue
            doc, etag, modified = update
            if code != doc.code:
                raise ValueError("来源不匹配")
            old = db.execute(
                "SELECT updated,body FROM passages WHERE code=? ORDER BY rowid", (code,)
            ).fetchall()
            if old and old[0][0] and (not doc.updated or doc.updated < old[0][0]):
                if rejected is None:
                    raise ValueError(f"{code} 不能用较早版本覆盖现有页面")
                rejected[code] = "页面日期缺失或早于已同步版本"
                continue
            if old == [(doc.updated, text) for text in doc.sections]:
                db.execute(
                    "UPDATE guide_sources SET synced_at=?,etag=?,modified=? WHERE code=?",
                    (stamp, etag, modified, code),
                )
                continue
            _remove(db, code, fts)
            _store(db, doc, stamp, fts, (etag, modified))
            changed += 1
        _stamp(db, stamp)
        _refresh_vectors(db, path)
    return changed
