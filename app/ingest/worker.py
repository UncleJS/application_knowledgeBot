# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Ingestion worker: claims queued jobs and runs parse -> chunk -> embed -> index.

Parsing runs in a child process with a timeout (app.ingest.supervise). While a job runs, a
heartbeat thread stamps ingest_jobs.heartbeat_UTC; jobs whose heartbeat goes stale (worker
crashed) are re-queued, or failed after MAX_ATTEMPTS. The embedding model and dimension come from
the DB settings (app.rag.runtime), not the env.
"""

from __future__ import annotations

import json
import logging
import signal
import threading
import time
import traceback
from pathlib import Path

from sqlalchemy import text

from app import db
from app.config import get_settings
from app.ingest import supervise
from app.ingest.parse import parse_in_child, tokenizer_for
from app.rag import llm, runtime

logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(name)s: %(message)s")
logging.Formatter.converter = time.gmtime
log = logging.getLogger("kbot.worker")

EMBED_BATCH = 16
HEARTBEAT_EVERY_S = 30
STALE_CHECK_EVERY_S = 300
_stop = False


class Superseded(RuntimeError):
    """The embedding model changed while this job ran; the switch already queued a new job."""


class Interrupted(RuntimeError):
    """The worker is stopping; the job goes back to the queue."""


def _handle_stop(*_):
    global _stop
    _stop = True
    log.info("stop requested; re-queueing the current job and exiting")


def _stopping() -> bool:
    return _stop


def wait_for_schema() -> None:
    db.wait_for_db()
    while not _stop:
        try:
            db.fetch_one("SELECT heartbeat_UTC FROM ingest_jobs LIMIT 1")
            db.fetch_one("SELECT 1 FROM settings LIMIT 1")
            return
        except Exception:  # noqa: BLE001
            log.info("waiting for schema migrations (run by kbot-app)")
            time.sleep(3)


def wait_for_embedder() -> None:
    warned = False
    while not _stop:
        model, dim, switching = "?", 0, False
        try:
            model, dim, switching = runtime.embed_config()
            if not warned:
                runtime.warn_if_env_differs(model)
                warned = True
            if switching:
                log.info("embedding-model switch in progress; waiting")
            else:
                llm.embed(["ping"], model=model, dim=dim)
                return
        except Exception as exc:  # noqa: BLE001
            log.info("waiting for embedding model %s (%s dims): %s", model, dim, exc)
        time.sleep(10)


def requeue_stale(stale_after_s: int = supervise.STALE_AFTER_S, startup: bool = False) -> None:
    """Running jobs with a stale (or missing) heartbeat belong to a dead worker: re-queue them,
    or fail them (and their documents) once they have used up MAX_ATTEMPTS. Jobs with a fresh
    heartbeat belong to a live worker and are left alone.

    startup=True: this is a single-worker design, so at startup EVERY running job is orphaned and
    is reclaimed regardless of heartbeat age. A graceful stop already re-queued its job, so a job
    still running means a crash/kill: the attempt counts (re-queue, or fail after MAX_ATTEMPTS;
    supervise.startup_action)."""
    requeued = failed = 0
    with db.engine().begin() as conn:
        rows = conn.execute(text(
            "SELECT id, document_id, attempts, heartbeat_UTC FROM ingest_jobs "
            "WHERE status = 'running' FOR UPDATE")).all()
        now = db.utcnow()
        for r in rows:
            if startup:
                action = supervise.startup_action(r.attempts, r.heartbeat_UTC, now, stale_after_s)
            else:
                action = supervise.stale_action(r.attempts, r.heartbeat_UTC, now, stale_after_s)
            if action == "requeue":
                conn.execute(text("UPDATE ingest_jobs SET status = 'queued', heartbeat_UTC = NULL "
                                  "WHERE id = :id"), {"id": r.id})
                conn.execute(text("UPDATE documents SET status = 'queued', progress = NULL "
                                  "WHERE id = :d AND status = 'processing'"), {"d": r.document_id})
                requeued += 1
            elif action == "fail":
                conn.execute(text("UPDATE ingest_jobs SET status = 'failed', error = :e, "
                                  "finished_UTC = :now WHERE id = :id"),
                             {"e": supervise.GAVE_UP_ERROR, "now": now, "id": r.id})
                conn.execute(text("UPDATE documents SET status = 'failed', error = :e, progress = NULL "
                                  "WHERE id = :d AND status = 'processing'"),
                             {"e": supervise.GAVE_UP_ERROR, "d": r.document_id})
                failed += 1
    if requeued or failed:
        log.info("stale jobs: %d re-queued, %d failed after %d attempts",
                 requeued, failed, supervise.MAX_ATTEMPTS)


def claim_job() -> dict | None:
    with db.engine().begin() as conn:
        row = conn.execute(text(
            "SELECT id, document_id FROM ingest_jobs WHERE status = 'queued' "
            "ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED")).first()
        if not row:
            return None
        now = db.utcnow()
        conn.execute(text("UPDATE ingest_jobs SET status = 'running', started_UTC = :now, "
                          "heartbeat_UTC = :now, attempts = attempts + 1, error = NULL "
                          "WHERE id = :id"), {"now": now, "id": row.id})
        conn.execute(text("UPDATE documents SET status = 'processing', error = NULL WHERE id = :d"),
                     {"d": row.document_id})
        return {"id": row.id, "document_id": row.document_id}


class Heartbeat:
    """Stamps ingest_jobs.heartbeat_UTC every HEARTBEAT_EVERY_S while a job runs."""

    def __init__(self, job_id: int) -> None:
        self.job_id = job_id
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._run, name=f"heartbeat-{job_id}", daemon=True)

    def _run(self) -> None:
        while not self._done.wait(HEARTBEAT_EVERY_S):
            try:
                db.execute("UPDATE ingest_jobs SET heartbeat_UTC = :now WHERE id = :id",
                           now=db.utcnow(), id=self.job_id)
            except Exception as exc:  # noqa: BLE001
                log.warning("heartbeat for job %s failed: %s", self.job_id, exc)

    def __enter__(self) -> Heartbeat:
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._done.set()
        self._thread.join(5)


def process(job: dict) -> None:
    doc = db.fetch_one("SELECT * FROM documents WHERE id = :id", id=job["document_id"])
    if not doc:
        db.execute("UPDATE ingest_jobs SET status = 'failed', error = 'document deleted', "
                   "finished_UTC = :now WHERE id = :id", now=db.utcnow(), id=job["id"])
        return
    model, dim, switching = runtime.embed_config()
    if switching:
        raise Interrupted("embedding-model switch in progress")
    s = get_settings()
    path = Path(s.docs_dir) / doc["stored_name"]
    t0 = time.monotonic()
    log.info("job %s: parsing %s (%s)", job["id"], doc["filename"], path.name)

    def progress(text_: str) -> None:
        db.execute("UPDATE documents SET progress = :p WHERE id = :d AND status = 'processing'",
                   p=text_[:200], d=doc["id"])
        db.execute("UPDATE ingest_jobs SET heartbeat_UTC = :now WHERE id = :id",
                   now=db.utcnow(), id=job["id"])

    ext = Path(doc["filename"]).suffix.lower()
    timeout = supervise.parse_timeout(s.parse_timeout_s, supervise.page_count_hint(path, ext))
    chunks, pages = supervise.run_in_child(
        parse_in_child, (str(path), doc["filename"], tokenizer_for(model)),
        timeout_s=timeout, on_progress=progress, should_stop=_stopping)
    if not chunks:
        raise ValueError("no text could be extracted (empty document or OCR found nothing)")
    log.info("job %s: %d chunks from %s page(s) in %.1fs", job["id"], len(chunks), pages,
             time.monotonic() - t0)

    vectors: list[list[float]] = []
    for i in range(0, len(chunks), EMBED_BATCH):
        if _stop:
            raise Interrupted("worker stopping")
        batch = chunks[i:i + EMBED_BATCH]
        progress(f"embedding chunks {i + 1}-{i + len(batch)} of {len(chunks)}")
        vectors.extend(llm.embed([c.embed_text[:8000] for c in batch], model=model, dim=dim))
    progress("saving to the index")

    with db.engine().begin() as conn:
        # The vectors must match the model the index holds now (a switch may have happened).
        # LOCK IN SHARE MODE holds the rows until commit: a switch sets embed_switching with an
        # UPDATE (INSERT .. ON DUPLICATE KEY UPDATE) that waits for this transaction, so it cannot
        # start rebuilding the index between this check and the INSERT below.
        current = {r[0]: r[1] for r in conn.execute(text(
            "SELECT `key`, value FROM settings "
            "WHERE `key` IN ('embed_model', 'embed_dim', 'embed_switching') LOCK IN SHARE MODE"))}
        if (current.get("embed_switching") == "1" or current.get("embed_model", model) != model
                or str(current.get("embed_dim", dim)) != str(dim)):
            raise Superseded(f"embedding model changed from {model} while indexing")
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


def requeue(job: dict, reason: str) -> None:
    """Put a job back without counting the attempt (graceful stop / switch in progress)."""
    log.info("job %s re-queued: %s", job["id"], reason)
    db.execute("UPDATE ingest_jobs SET status = 'queued', heartbeat_UTC = NULL, "
               "attempts = GREATEST(attempts - 1, 0) WHERE id = :id", id=job["id"])
    db.execute("UPDATE documents SET status = 'queued', progress = NULL "
               "WHERE id = :d AND status = 'processing'", d=job["document_id"])


def supersede(job: dict, reason: str) -> None:
    """Close a job whose results are obsolete. The switch normally queued a newer job and reset
    the document; if it failed before doing so, make sure the document is queued again."""
    log.info("job %s superseded: %s", job["id"], reason)
    now = db.utcnow()
    with db.engine().begin() as conn:
        conn.execute(text("UPDATE ingest_jobs SET status = 'failed', error = :e, finished_UTC = :now "
                          "WHERE id = :id"),
                     {"e": f"superseded: {reason}"[:2000], "now": now, "id": job["id"]})
        doc = conn.execute(text("SELECT status FROM documents WHERE id = :d FOR UPDATE"),
                           {"d": job["document_id"]}).first()
        if doc is None:
            return
        queued = conn.execute(text("SELECT 1 FROM ingest_jobs WHERE document_id = :d "
                                   "AND status = 'queued' LIMIT 1"), {"d": job["document_id"]}).first()
        if not queued:
            conn.execute(text("INSERT INTO ingest_jobs (document_id, status, queued_UTC) "
                              "VALUES (:d, 'queued', :now)"), {"d": job["document_id"], "now": now})
        if doc.status == "processing":
            conn.execute(text("UPDATE documents SET status = 'queued', progress = NULL "
                              "WHERE id = :d"), {"d": job["document_id"]})
        else:  # never leave a stale progress line from this obsolete job on the document
            conn.execute(text("UPDATE documents SET progress = NULL WHERE id = :d"),
                         {"d": job["document_id"]})


def fail(job: dict, exc: Exception) -> None:
    if isinstance(exc, (supervise.ChildError, supervise.ChildTimeout)):
        msg = str(exc)[:2000]  # already "ExcClass: message" / a plain explanation
        log.error("job %s failed: %s", job["id"], msg)
    else:
        msg = f"{exc.__class__.__name__}: {exc}"[:2000]
        log.error("job %s failed: %s\n%s", job["id"], msg, traceback.format_exc())
    now = db.utcnow()
    db.execute("UPDATE ingest_jobs SET status = 'failed', error = :e, finished_UTC = :now "
               "WHERE id = :id", e=msg, now=now, id=job["id"])
    db.execute("UPDATE documents SET status = 'failed', error = :e, progress = NULL WHERE id = :d",
               e=msg, d=job["document_id"])


def run_job(job: dict) -> None:
    with Heartbeat(job["id"]):
        try:
            process(job)
        except (Interrupted, supervise.ChildStopped) as exc:
            requeue(job, str(exc))
        except Superseded as exc:
            supersede(job, str(exc))
        except Exception as exc:  # noqa: BLE001
            fail(job, exc)


def main() -> None:
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    wait_for_schema()
    if _stop:
        return
    requeue_stale(startup=True)  # before waiting for the embedder: orphaned jobs show as queued
    wait_for_embedder()
    last_stale_check = time.monotonic()
    log.info("worker ready")
    while not _stop:
        if time.monotonic() - last_stale_check > STALE_CHECK_EVERY_S:
            last_stale_check = time.monotonic()
            try:
                requeue_stale()
            except Exception as exc:  # noqa: BLE001
                log.warning("stale-job check failed: %s", exc)
        try:
            if runtime.embed_config()[2]:  # switch in progress: don't start new work
                time.sleep(5)
                continue
            job = claim_job()
        except Exception as exc:  # noqa: BLE001
            log.warning("claim failed: %s", exc)
            time.sleep(5)
            continue
        if not job:
            time.sleep(2)
            continue
        run_job(job)


if __name__ == "__main__":
    main()
