# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Switch the embedding model: rebuild chunks.embedding as VECTOR(n) and re-index everything.

Steps (one maintenance run, serialised with a MariaDB named lock):
1. settings.embed_switching = 1 (chat answers "switch in progress"; the worker stops claiming jobs
   and discards in-flight results).
2. Drop the HNSW index, empty `chunks`, change the column to VECTOR(n), recreate the index.
3. Record embed_model / embed_dim, queue a job for every document.
4. settings.embed_switching = 0.
If step 2 or 3 fails, embed_switching stays 1 so nobody uses a half-rebuilt index; run the switch
again (it is safe to repeat).
"""

from __future__ import annotations

import logging
import re

from sqlalchemy import text

from app import db

log = logging.getLogger(__name__)

MODEL_RE = re.compile(r"^[A-Za-z0-9._:/@+-]{1,128}$")
MAX_DIM = 16383  # MariaDB VECTOR(n) upper bound
LOCK_NAME = "kbot_embed_switch"


class SwitchError(RuntimeError):
    pass


def valid_model_name(name: str) -> bool:
    return bool(MODEL_RE.match(name or ""))


def index_stats() -> dict[str, int]:
    row = db.fetch_one("SELECT (SELECT COUNT(*) FROM chunks) AS chunks, "
                       "(SELECT COUNT(*) FROM documents) AS documents, "
                       "(SELECT COUNT(*) FROM documents WHERE status IN ('queued','processing')) "
                       "AS pending")
    return {k: int(v or 0) for k, v in (row or {}).items()}


def rebuild_statements(dim: int) -> list[str]:
    if not 1 <= int(dim) <= MAX_DIM:
        raise SwitchError(f"dimension {dim} is outside 1..{MAX_DIM}")
    return [
        "ALTER TABLE chunks DROP INDEX IF EXISTS vx_chunks_embedding",
        "TRUNCATE TABLE chunks",
        f"ALTER TABLE chunks MODIFY embedding VECTOR({int(dim)}) NOT NULL",
        "ALTER TABLE chunks ADD VECTOR INDEX vx_chunks_embedding (embedding) M=16 DISTANCE=cosine",
    ]


def switch_embedding(model: str, dim: int) -> int:
    """Run the switch (sync; call via run_in_threadpool). Returns the number of documents queued."""
    if not valid_model_name(model):
        raise SwitchError("invalid model name")
    statements = rebuild_statements(dim)
    with db.engine().connect() as conn:
        got = conn.execute(text("SELECT GET_LOCK(:n, 0)"), {"n": LOCK_NAME}).scalar()
        if got != 1:
            raise SwitchError("another embedding-model switch is already running")
        try:
            db.set_setting("embed_switching", "1")
            log.warning("switching embedding model to %s (%d dims): rebuilding the index", model, dim)
            for sql in statements:  # DDL auto-commits in MariaDB
                conn.execute(text(sql))
            conn.commit()
            now = db.utcnow()
            with db.engine().begin() as tx:
                for k, v in (("embed_model", model), ("embed_dim", str(int(dim)))):
                    tx.execute(text("INSERT INTO settings (`key`, value, updated_UTC) VALUES (:k, :v, :t) "
                                    "ON DUPLICATE KEY UPDATE value = VALUES(value), "
                                    "updated_UTC = VALUES(updated_UTC)"), {"k": k, "v": v, "t": now})
                tx.execute(text("INSERT INTO ingest_jobs (document_id, status, queued_UTC) "
                                "SELECT d.id, 'queued', :t FROM documents d WHERE NOT EXISTS ("
                                "SELECT 1 FROM ingest_jobs j WHERE j.document_id = d.id "
                                "AND j.status = 'queued')"), {"t": now})
                n = tx.execute(text("UPDATE documents SET status = 'queued', error = NULL, "
                                    "progress = NULL, chunk_count = 0, indexed_UTC = NULL")).rowcount
            db.set_setting("embed_switching", "0")
            log.warning("embedding model is now %s; %d document(s) queued for re-indexing", model, n)
            return n
        finally:
            try:
                conn.execute(text("SELECT RELEASE_LOCK(:n)"), {"n": LOCK_NAME})
                conn.commit()
            except Exception:  # noqa: BLE001
                log.warning("could not release %s lock", LOCK_NAME, exc_info=True)
