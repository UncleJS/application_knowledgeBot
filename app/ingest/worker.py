# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Ingestion worker: claims queued jobs and runs parse -> chunk -> embed -> index."""

from __future__ import annotations

import json
import logging
import signal
import time
import traceback
from pathlib import Path

from sqlalchemy import text

from app import db
from app.config import get_settings
from app.ingest.parse import parse_file
from app.rag import llm

logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(name)s: %(message)s")
logging.Formatter.converter = time.gmtime
log = logging.getLogger("kbot.worker")

EMBED_BATCH = 16
_stop = False


def _handle_stop(*_):
    global _stop
    _stop = True
    log.info("stop requested; finishing current job")


def wait_for_schema() -> None:
    db.wait_for_db()
    while not _stop:
        try:
            db.fetch_one("SELECT 1 FROM settings LIMIT 1")
            return
        except Exception:  # noqa: BLE001
            log.info("waiting for schema migrations (run by kbot-app)")
            time.sleep(3)


def wait_for_embedder() -> None:
    while not _stop:
        try:
            llm.embed(["ping"])
            return
        except Exception as exc:  # noqa: BLE001
            log.info("waiting for embedding model %s: %s", get_settings().embed_model, exc)
            time.sleep(10)


def requeue_stale() -> None:
    """Jobs left 'running' by a crashed/stopped worker go back to the queue."""
    n = db.execute("UPDATE ingest_jobs SET status = 'queued' WHERE status = 'running'")
    if n:
        db.execute("UPDATE documents d JOIN ingest_jobs j ON j.document_id = d.id "
                   "SET d.status = 'queued' WHERE j.status = 'queued' AND d.status = 'processing'")
        log.info("re-queued %s stale job(s)", n)


def claim_job() -> dict | None:
    with db.engine().begin() as conn:
        row = conn.execute(text(
            "SELECT id, document_id FROM ingest_jobs WHERE status = 'queued' "
            "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED")).first()
        if not row:
            return None
        now = db.utcnow()
        conn.execute(text("UPDATE ingest_jobs SET status = 'running', started_UTC = :now, "
                          "attempts = attempts + 1, error = NULL WHERE id = :id"),
                     {"now": now, "id": row.id})
        conn.execute(text("UPDATE documents SET status = 'processing', error = NULL WHERE id = :d"),
                     {"d": row.document_id})
        return {"id": row.id, "document_id": row.document_id}


def process(job: dict) -> None:
    doc = db.fetch_one("SELECT * FROM documents WHERE id = :id", id=job["document_id"])
    if not doc:
        db.execute("UPDATE ingest_jobs SET status = 'failed', error = 'document deleted', "
                   "finished_UTC = :now WHERE id = :id", now=db.utcnow(), id=job["id"])
        return
    path = Path(get_settings().docs_dir) / doc["stored_name"]
    t0 = time.monotonic()
    log.info("job %s: parsing %s (%s)", job["id"], doc["filename"], path.name)

    def progress(text_: str) -> None:
        db.execute("UPDATE documents SET progress = :p WHERE id = :d", p=text_[:200], d=doc["id"])

    chunks, pages = parse_file(path, doc["filename"], progress)
    if not chunks:
        raise ValueError("no text could be extracted (empty document or OCR found nothing)")
    log.info("job %s: %d chunks from %s page(s) in %.1fs", job["id"], len(chunks), pages,
             time.monotonic() - t0)

    vectors: list[list[float]] = []
    for i in range(0, len(chunks), EMBED_BATCH):
        batch = chunks[i:i + EMBED_BATCH]
        progress(f"embedding chunks {i + 1}-{i + len(batch)} of {len(chunks)}")
        vectors.extend(llm.embed([c.embed_text[:8000] for c in batch]))
    progress("saving to the index")

    with db.engine().begin() as conn:
        conn.execute(text("DELETE FROM chunks WHERE document_id = :d"), {"d": doc["id"]})
        conn.execute(
            text("INSERT INTO chunks (document_id, collection_id, ord, page_from, page_to, heading, "
                 "text, embedding) VALUES (:d, :c, :o, :pf, :pt, :h, :t, VEC_FromText(:v))"),
            [{"d": doc["id"], "c": doc["collection_id"], "o": i, "pf": ch.page_from,
              "pt": ch.page_to, "h": ch.heading, "t": ch.text, "v": json.dumps(vec)}
             for i, (ch, vec) in enumerate(zip(chunks, vectors))],
        )
        now = db.utcnow()
        conn.execute(text("UPDATE documents SET status = 'indexed', error = NULL, progress = NULL, pages = :p, "
                          "chunk_count = :n, indexed_UTC = :now WHERE id = :d"),
                     {"p": pages, "n": len(chunks), "now": now, "d": doc["id"]})
        conn.execute(text("UPDATE ingest_jobs SET status = 'done', finished_UTC = :now WHERE id = :id"),
                     {"now": now, "id": job["id"]})
    log.info("job %s: indexed %s in %.1fs", job["id"], doc["filename"], time.monotonic() - t0)


def fail(job: dict, exc: Exception) -> None:
    msg = f"{exc.__class__.__name__}: {exc}"[:2000]
    log.error("job %s failed: %s\n%s", job["id"], msg, traceback.format_exc())
    now = db.utcnow()
    db.execute("UPDATE ingest_jobs SET status = 'failed', error = :e, finished_UTC = :now "
               "WHERE id = :id", e=msg, now=now, id=job["id"])
    db.execute("UPDATE documents SET status = 'failed', error = :e, progress = NULL WHERE id = :d",
               e=msg, d=job["document_id"])


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    wait_for_schema()
    wait_for_embedder()
    requeue_stale()
    log.info("worker ready")
    while not _stop:
        try:
            job = claim_job()
        except Exception as exc:  # noqa: BLE001
            log.warning("claim failed: %s", exc)
            time.sleep(5)
            continue
        if not job:
            time.sleep(2)
            continue
        try:
            process(job)
        except Exception as exc:  # noqa: BLE001
            fail(job, exc)


if __name__ == "__main__":
    main()
