"""与个人资料分开的公开指南索引。首次离线使用时只在内存中索引随包摘要。"""

import logging
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from app.db.database import database_path
from app.knowledge.catalog import CATALOG, PUBLISHER, Document, bundled
from app.memory.vendor.deermem_relevance import build_idf, iter_fallback_tokens, lexical_relevance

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
    updated: str
    text: str


@dataclass(frozen=True, slots=True)
class Matches:
    passages: tuple[Passage, ...]
    synced_at: str | None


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
        heading = " ".join(_tokens(guide.title + " " + guide.subject))
        for text in doc.sections:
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


def publish(documents: tuple[Document, ...], path: Path | None = None) -> None:
    """整批核对完才替换旧段落和全文索引，任何写入异常均回滚。"""
    path = path or index_path()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tables and "guide_meta" not in tables:
            raise ValueError("目标不是校园知识库，已停止写入")
        _build(db, documents, datetime.now(UTC).isoformat(timespec="seconds"))


def _read(db: sqlite3.Connection, *, terms=(), limit=3, codes=()) -> Matches:
    meta = db.execute("SELECT version,synced_at FROM guide_meta").fetchone()
    if not meta or meta[0] != VERSION:
        raise ValueError("索引版本需要更新")
    if codes:
        passages = []
        for code in dict.fromkeys(codes):
            rows = db.execute(
                "SELECT updated,body FROM passages WHERE code=? ORDER BY rowid", (code,)
            ).fetchall()
            if code in CATALOG and rows:
                text = "\n".join(r[1] for r in rows)
                if len(text) <= 700:
                    passages.append(Passage(code, rows[0][0], text))
        return Matches(tuple(passages), meta[1])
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
        ranks = {key: 1 / (i + 1) for i, (key,) in enumerate(hits)}
    # 01.1 只有十余段。用各段的词频分布降低通用词权重，兼顾标题和正文。
    rows = db.execute(
        "SELECT rowid, code, updated, body, heading, tokens FROM passages ORDER BY rowid"
    ).fetchall()
    if not rows or {r[1] for r in rows} != CATALOG.keys():
        raise ValueError("索引缺少指南")
    corpus = [(r[4] + " " + r[5]).split() for r in rows]
    idf = build_idf(corpus)
    ranked = {}
    paragraphs = {}
    for (key, code, updated, text, _, _), tokens in zip(rows, corpus, strict=True):
        paragraphs.setdefault(code, []).append(text)
        overlap = lexical_relevance(
            " ".join(terms), text, idf=idf, query_tokens=terms, content_tokens=tokens
        )
        score = overlap + ranks.get(key, 0) * 0.2
        if score and (code not in ranked or score > ranked[code][0]):
            ranked[code] = (score, Passage(code, updated, text))
    # 按小段命中，短指南补齐同页相邻条款，避免同一页占满前几名。
    result = []
    for _, p in sorted(ranked.values(), key=lambda pair: pair[0], reverse=True)[:limit]:
        body = "\n".join(paragraphs[p.code])
        result.append(Passage(p.code, p.updated, body) if len(body) <= 500 else p)
    return Matches(tuple(result), meta[1])


def _lookup(path=None, **options) -> Matches:
    path = path or index_path()
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as db:
                db.execute("BEGIN")
                return _read(db, **options)
        except (sqlite3.Error, ValueError, TypeError):
            logger.warning("[Knowledge] 本机索引不可用，改用随包摘要。")
    with closing(sqlite3.connect(":memory:")) as db:
        _build(db, bundled(), None)
        return _read(db, **options)


def search(query: str, *, limit: int = 3, path: Path | None = None) -> Matches:
    # 当前只有一个发布机构，机构名本身没有区分不同办事事项的能力。
    common = set(_tokens(PUBLISHER))
    terms = [t for t in dict.fromkeys(_tokens(query)) if t not in common][:64]
    if not terms or limit <= 0:
        return Matches((), None)
    return _lookup(path, terms=terms, limit=limit)


def reread(codes: tuple[str, ...]) -> Matches:
    """按上轮引用重新从当前索引取依据，历史答案本身不能证明条款。"""
    return _lookup(codes=codes) if codes else Matches((), None)
