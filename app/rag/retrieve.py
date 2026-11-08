# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Hybrid retrieval: MariaDB vector search + FULLTEXT, merged with Reciprocal Rank Fusion."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import bindparam, text

from app import db

RRF_K = 60
CANDIDATES = 24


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


def _vector_ids(vec: list[float], coll_ids: list[int]) -> list[int]:
    sql = text(
        "SELECT id FROM chunks WHERE collection_id IN :colls "
        "ORDER BY VEC_DISTANCE_COSINE(embedding, VEC_FromText(:v)) LIMIT :n"
    ).bindparams(bindparam("colls", expanding=True))
    with db.engine().connect() as conn:
        rows = conn.execute(sql, {"colls": coll_ids, "v": json.dumps(vec), "n": CANDIDATES})
        return [r[0] for r in rows]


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
