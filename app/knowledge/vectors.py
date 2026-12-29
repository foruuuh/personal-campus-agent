"""指南向量与正文共用 SQLite 事务。缓存键由模型版本和实际编码内容决定。"""

import hashlib
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from app.knowledge import embedding
from app.knowledge.embedding import DIM, VectorUnavailable
from app.knowledge.retrieval import Segment


@dataclass(frozen=True, slots=True)
class VectorBuild:
    total: int
    encoded: int


def enabled(db: sqlite3.Connection) -> bool:
    return bool(
        db.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='guide_vectors'"
        ).fetchone()
    )


def _fingerprint(row: Segment) -> str:
    content = f"{embedding.MODEL_ID}\0{row.document}".encode()
    return hashlib.sha256(content).hexdigest()


def _cached(db: sqlite3.Connection) -> dict[str, bytes]:
    # 对于失效或损坏的行，下次构建只重算对应片段。
    return {
        key: data
        for key, data, digest in db.execute("SELECT fingerprint, data, digest FROM guide_vectors")
        if isinstance(data, bytes)
        and len(data) == DIM * 4
        and hashlib.sha256(data).digest() == digest
    }


def build(db: sqlite3.Connection, path: Path, rows: list[Segment]) -> VectorBuild:
    """仅由显式建库和同步调用。先算完再替换，失败时不留下半张向量表。"""
    encoder = embedding.encoder(path)
    cached = _cached(db) if enabled(db) else {}
    vectors = {}
    encoded = 0
    for row in rows:
        key = _fingerprint(row)
        if key in vectors:
            continue
        if key in cached:
            vectors[key] = cached[key]
        else:
            vectors[key] = encoder.encode(row.document).tobytes()
            encoded += 1
    db.execute(
        "CREATE TABLE IF NOT EXISTS guide_vectors ("
        "fingerprint TEXT PRIMARY KEY, data BLOB NOT NULL, digest BLOB NOT NULL)"
    )
    # 只淘汰失效内容。未变化的来源保留向量和行标识。
    obsolete = {
        key for (key,) in db.execute("SELECT fingerprint FROM guide_vectors")
    } - vectors.keys()
    db.executemany("DELETE FROM guide_vectors WHERE fingerprint=?", ((k,) for k in obsolete))
    db.executemany(
        "INSERT OR REPLACE INTO guide_vectors VALUES (?, ?, ?)",
        (
            (key, data, hashlib.sha256(data).digest())
            for key, data in vectors.items()
            if key not in cached
        ),
    )
    return VectorBuild(len(rows), encoded)


def vector_scores(
    db: sqlite3.Connection, path: Path, rows: list[Segment], query: str
) -> dict[int, float]:
    if not enabled(db):
        raise VectorUnavailable("未构建向量索引")
    cached = _cached(db)
    keys = [_fingerprint(row) for row in rows]
    if any(key not in cached for key in keys):
        raise VectorUnavailable("向量不完整或与当前指南不匹配，请重新运行 embed")
    encoder = embedding.encoder(path)
    vector = encoder.encode(query, query=True)
    import numpy as np

    matrix = np.frombuffer(b"".join(cached[k] for k in keys), dtype="<f4").reshape(-1, DIM)
    scores = matrix @ vector
    if not np.isfinite(scores).all():
        raise VectorUnavailable("向量索引包含无效值，请重新运行 embed")
    return {row.key: float(v) for row, v in zip(rows, scores, strict=True)}
