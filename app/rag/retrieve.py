# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Hybrid retrieval: MariaDB vector search + FULLTEXT, merged with Reciprocal Rank Fusion."""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from typing import Any

from sqlalchemy import bindparam, text

from app import db

log = logging.getLogger(__name__)

RRF_K = 60
CANDIDATES = 40           # per list (vector, fulltext) and after fusion (reranker input)
VECTOR_LIMIT_MAX = 1000
MIN_SHARE = 0.02
COUNTS_TTL_S = 30.0

_counts_lock = threading.Lock()
_counts: tuple[float, dict[int, int]] | None = None
_ef_search_supported = True


def allowed_collection_ids(user: dict[str, Any]) -> list[int]:
    """Admins see every collection; users see public ones plus those granted to them."""
    if user["role"] == "admin":
        rows = db.fetch_all("SELECT id FROM collections")
    else:
        rows = db.fetch_all(
            "SELECT id FROM collections WHERE is_public = 1 "
            "UNION SELECT collection_id FROM collection_access WHERE user_id = :uid",
            uid=user["id"],
        )
    return [r["id"] for r in rows]


def rrf_merge(ranked_lists: list[list[int]], k: int = RRF_K) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion of several ranked id lists -> [(id, score)] best first."""
    scores: dict[int, float] = {}
    for ranked in ranked_lists:
        for rank, item in enumerate(ranked):
            scores[item] = scores.get(item, 0.0) + 1.0 / (k + rank + 1)
    return sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))


def vector_limit(candidates: int, allowed_chunks: int, total_chunks: int) -> int:
    """How many nearest neighbours to ask HNSW for so that, after the collection filter (which
    MariaDB applies after the index search), about `candidates` remain."""
    if total_chunks <= 0 or allowed_chunks >= total_chunks:
        return candidates
    share = max(allowed_chunks / total_chunks, MIN_SHARE)
    return min(VECTOR_LIMIT_MAX, max(candidates, math.ceil(candidates / share)))


def invalidate_counts() -> None:
    """Drop the cached chunk counts (in this process) so the next search re-reads them."""
    global _counts
    with _counts_lock:
        _counts = None


def _chunk_counts(fresh: bool = False) -> dict[int, int]:
    """Chunks per collection, cached for COUNTS_TTL_S (fresh=True bypasses the cache)."""
    global _counts
    now = time.monotonic()
    with _counts_lock:
        if not fresh and _counts and now - _counts[0] < COUNTS_TTL_S:
            return _counts[1]
    rows = db.fetch_all("SELECT collection_id, COUNT(*) AS n FROM chunks GROUP BY collection_id")
    counts = {r["collection_id"]: int(r["n"]) for r in rows}
    with _counts_lock:
        _counts = (now, counts)
    return counts


def _set_ef_search(conn, n: int) -> None:
    """Widen the HNSW search beam to match the LIMIT (MariaDB >= 11.7: mhnsw_ef_search)."""
    global _ef_search_supported
    if not _ef_search_supported:
        return
    try:
        conn.execute(text(f"SET SESSION mhnsw_ef_search = {max(20, min(int(n), 10000))}"))
    except Exception as exc:  # noqa: BLE001
        _ef_search_supported = False
        log.warning("mhnsw_ef_search not supported (%s); using the server default", exc)


def _vector_ids(vec: list[float], coll_ids: list[int]) -> list[int]:
    counts = _chunk_counts()
    allowed = sum(counts.get(c, 0) for c in coll_ids)
    if not allowed:
        # The cache may predate a document the worker (another process) just indexed: re-read
        # before concluding there is nothing to search.
        counts = _chunk_counts(fresh=True)
        allowed = sum(counts.get(c, 0) for c in coll_ids)
    if not allowed:
        return []
    limit = vector_limit(CANDIDATES, allowed, sum(counts.values()))
    sql = text(
        "SELECT id FROM chunks WHERE collection_id IN :colls "
        "ORDER BY VEC_DISTANCE_COSINE(embedding, VEC_FromText(:v)) LIMIT :n"
    ).bindparams(bindparam("colls", expanding=True))
    with db.engine().connect() as conn:
        _set_ef_search(conn, limit)
        rows = conn.execute(sql, {"colls": coll_ids, "v": json.dumps(vec), "n": limit})
        return [r[0] for r in rows][:CANDIDATES]


def _fulltext_ids(query: str, coll_ids: list[int]) -> list[int]:
    if not query.strip():
        return []
    sql = text(
        "SELECT id FROM chunks WHERE collection_id IN :colls "
        "AND MATCH(text) AGAINST (:q IN NATURAL LANGUAGE MODE) "
        "ORDER BY MATCH(text) AGAINST (:q IN NATURAL LANGUAGE MODE) DESC LIMIT :n"
    ).bindparams(bindparam("colls", expanding=True))
    with db.engine().connect() as conn:
        rows = conn.execute(sql, {"colls": coll_ids, "q": query[:1000], "n": CANDIDATES})
        return [r[0] for r in rows]


def search(vec: list[float], query: str, coll_ids: list[int], top_k: int = 6) -> list[dict[str, Any]]:
    """Hybrid search; returns up to `top_k` chunks best first (pass CANDIDATES to rerank later)."""
    if not coll_ids:
        return []
    merged = rrf_merge([_vector_ids(vec, coll_ids), _fulltext_ids(query, coll_ids)])[:top_k]
    if not merged:
        return []
    ids = [cid for cid, _ in merged]
    sql = text(
        "SELECT c.id, c.document_id, c.page_from, c.page_to, c.heading, c.text, "
        "d.filename, d.mime FROM chunks c JOIN documents d ON d.id = c.document_id "
        "WHERE c.id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    with db.engine().connect() as conn:
        by_id = {r.id: dict(r._mapping) for r in conn.execute(sql, {"ids": ids})}
    out = []
    for cid, score in merged:
        if cid in by_id:
            out.append({**by_id[cid], "score": round(score, 5)})
    return out
