"""与个人资料分开的公开指南索引。首次离线使用时只在内存中索引随包摘要。"""

import logging
import os
import re
import sqlite3
import unicodedata
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from app.db.database import database_path
from app.knowledge import vectors
from app.knowledge.catalog import CATALOG, PUBLISHER, SECTION_BREAK, Document, bundled
from app.knowledge.embedding import VectorUnavailable
from app.knowledge.retrieval import RankedPage, evidence_text, lexical_scores, rank_pages, segments
from app.memory.vendor.deermem_relevance import iter_fallback_tokens

logger = logging.getLogger("campus.trace")
VERSION = 1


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


@dataclass(frozen=True, slots=True)
class Matches:
    passages: tuple[Passage, ...]
    synced_at: str | None
    ranking: tuple[RankedPage, ...] = field(default=(), repr=False, compare=False)
    vector_note: str = field(default="", compare=False)

    @property
    def hybrid(self) -> bool:
        return bool(self.ranking and self.ranking[0].rrf is not None)


def _tokens(text: str) -> list[str]:
    # 在现有双字切分上保留连续三字，减少两个短词偶然相同的影响。
    normalized = unicodedata.normalize("NFKC", text).casefold()
    terms = list(iter_fallback_tokens(normalized))
    terms.extend(re.findall(r"(?=([\u3400-\u9fff]{3}))", normalized))
    return terms


def _build(db: sqlite3.Connection, documents: tuple[Document, ...], stamp: str | None):
    if len(documents) != len(CATALOG) or {d.code for d in documents} != CATALOG.keys():
        raise ValueError("指南清单不完整")
    rows = []
    for doc in documents:
        guide = CATALOG[doc.code]
        if not doc.sections or any(not s.strip() for s in doc.sections):
            raise ValueError("指南段落不能为空")
        for text in doc.sections:
            heading = " ".join(_tokens(guide.heading(text)))
            rows.append((doc.code, doc.updated, text, heading, " ".join(_tokens(text))))
    db.execute("CREATE TABLE IF NOT EXISTS guide_meta(version INTEGER, synced_at TEXT)")
    db.execute("DELETE FROM guide_meta")
    db.execute("INSERT INTO guide_meta VALUES (?,?)", (VERSION, stamp))
    db.execute(
        "CREATE TABLE IF NOT EXISTS passages(code TEXT, updated TEXT, body TEXT, "
        "heading TEXT, tokens TEXT)"
    )
    db.execute("DELETE FROM passages")
    db.executemany("INSERT INTO passages VALUES (?,?,?,?,?)", rows)
    # 少数 Python 发行版没有 FTS5，此时保留正文并使用同一批分词做稀疏检索。
    if db.execute("SELECT sqlite_compileoption_used('ENABLE_FTS5')").fetchone()[0]:
        db.execute("CREATE VIRTUAL TABLE IF NOT EXISTS terms USING fts5(heading, tokens)")
        db.execute("DELETE FROM terms")
        db.execute(
            "INSERT INTO terms(rowid,heading,tokens) SELECT rowid,heading,tokens FROM passages"
        )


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
        if vectors.enabled(db):
            try:
                vectors.build(db, path, segments(db))
            except VectorUnavailable as exc:
                logger.warning("[Knowledge] 本次只更新词项索引。%s", exc)


def build_vectors(path: Path | None = None) -> vectors.VectorBuild:
    """未同步时用当前版本的内置摘要，不伪造同步时间。"""
    path = path or index_path()
    with _writer(path) as db:
        has_index = db.execute("SELECT 1 FROM sqlite_master WHERE name='guide_meta'").fetchone()
        if not has_index or _check_version(db)[1] is None:
            _build(db, bundled(), None)
        return vectors.build(db, path, segments(db))


def _check_version(db: sqlite3.Connection):
    meta = db.execute("SELECT version,synced_at FROM guide_meta").fetchone()
    if not meta or meta[0] != VERSION:
        raise ValueError("索引版本需要更新")
    return meta


def _read(db: sqlite3.Connection, *, terms=(), query="", path=None, limit=3, codes=()) -> Matches:
    meta = _check_version(db)
    rows = segments(db)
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
                passages.append(Passage(code, page[0].updated, text))
        return Matches(tuple(passages), meta[1])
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
    result = []
    for hit in ranking[:limit]:
        row = hit.segment
        body = evidence_text(row, pages[row.code], lexical, dense)
        result.append(Passage(row.code, row.updated, body))
    return Matches(tuple(result), meta[1], tuple(ranking), note)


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
        return _read(db, **options)


def search(query: str, *, limit: int = 3, path: Path | None = None, hybrid: bool = True) -> Matches:
    # 当前只有一个发布机构，机构名本身没有区分不同办事事项的能力。
    common = set(_tokens(PUBLISHER))
    terms = [t for t in dict.fromkeys(_tokens(query)) if t not in common][:64]
    if not terms or limit <= 0:
        return Matches((), None)
    return _lookup(path, terms=terms, query=query if hybrid else "", limit=limit)


def reread(codes: tuple[str, ...]) -> Matches:
    """按上轮引用重新从当前索引取依据，历史答案本身不能证明条款。"""
    return _lookup(codes=codes) if codes else Matches((), None)
