# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Run work in a child process with a timeout, plus the job-recovery policy. Stdlib only.

Parsing runs in a fresh `spawn` child per job. Docling's models are reloaded each time (a few
seconds), which is cheap next to OCR/layout work and buys: a hung or runaway parse can be killed
without killing the worker, and memory Docling/torch leak is returned to the OS after every job.
"""

from __future__ import annotations

import logging
import multiprocessing as mp
import queue as queue_mod
import time
import traceback
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 3
STALE_AFTER_S = 600       # a running job whose heartbeat is older than this is presumed dead
SECONDS_PER_PAGE = 20
GAVE_UP_ERROR = f"gave up after {MAX_ATTEMPTS} attempts (worker crashed or timed out)"

_child_queue: Any = None


class ChildError(RuntimeError):
    """The target raised in the child; the message is 'ExcClass: message'."""


class ChildTimeout(RuntimeError):
    pass


class ChildStopped(RuntimeError):
    """The parent was asked to stop; the child was terminated."""


def parse_timeout(base_s: int, pages: int | None) -> int:
    """Timeout for one parse: the base, raised to SECONDS_PER_PAGE * pages for long documents."""
    return max(int(base_s), SECONDS_PER_PAGE * int(pages or 0))


def stale_action(attempts: int, heartbeat: datetime | None, now: datetime,
                 stale_after_s: int = STALE_AFTER_S, max_attempts: int = MAX_ATTEMPTS) -> str | None:
    """What to do with a job found in status 'running': None (alive, leave it), 'requeue', 'fail'."""
    if heartbeat is not None and now - heartbeat < timedelta(seconds=stale_after_s):
        return None
    return "fail" if attempts >= max_attempts else "requeue"


def startup_action(attempts: int, heartbeat: datetime | None, now: datetime,
                   stale_after_s: int = STALE_AFTER_S, max_attempts: int = MAX_ATTEMPTS) -> str:
    """What to do at worker startup with a job found in status 'running': 'requeue' or 'fail'.

    There is a single worker, so at startup every running job is orphaned and is reclaimed,
    whatever its heartbeat age. A graceful stop (SIGTERM) already re-queues the current job, so a
    job still 'running' here means the worker crashed or was killed (OOM, SIGKILL) during it. The
    attempt therefore counts: 'requeue' while attempts < max_attempts, else 'fail', so a job that
    keeps crashing the worker is given up on. heartbeat, now and stale_after_s are accepted for a
    signature matching stale_action but do not affect the result.
    """
    del heartbeat, now, stale_after_s
    return "fail" if attempts >= max_attempts else "requeue"


def report(text: str) -> None:
    """Progress from inside the child (no-op outside a child started by run_in_child)."""
    if _child_queue is not None:
        try:
            _child_queue.put(("progress", str(text)[:200]))
        except Exception:  # noqa: BLE001
            pass


def _child_main(q, target: Callable[..., Any], args: tuple) -> None:
    global _child_queue
    import signal

    signal.signal(signal.SIGINT, signal.SIG_IGN)  # the parent decides when we stop
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)sZ %(levelname)s %(name)s[child]: %(message)s")
    logging.Formatter.converter = time.gmtime
    _child_queue = q
    try:
        result = target(*args)
    except BaseException as exc:  # noqa: BLE001
        q.put(("error", f"{exc.__class__.__name__}: {exc}", traceback.format_exc()))
    else:
        q.put(("ok", result))


def _stop_child(proc) -> None:
    if proc.is_alive():
        proc.terminate()
        proc.join(5)
    if proc.is_alive():
        proc.kill()
        proc.join(5)


def run_in_child(target: Callable[..., Any], args: tuple = (), timeout_s: float = 1800,
                 on_progress: Callable[[str], None] | None = None,
                 should_stop: Callable[[], bool] | None = None, poll_s: float = 0.5) -> Any:
    """Run `target(*args)` in a spawned child and return its (picklable) result.

    `target` must be importable at module level. Inside it, call `supervise.report(text)` to send
    progress; the parent hands it to `on_progress`. Raises ChildTimeout (child killed),
    ChildStopped (should_stop() became true; child killed) or ChildError (target raised or the
    child died).
    """
    ctx = mp.get_context("spawn")
    q = ctx.Queue()
    proc = ctx.Process(target=_child_main, args=(q, target, tuple(args)), daemon=True)
    proc.start()
    deadline = time.monotonic() + timeout_s
    try:
        while True:
            try:
                msg = q.get(timeout=poll_s)
            except queue_mod.Empty:
                msg = None
            if msg is not None:
                kind = msg[0]
                if kind == "progress":
                    if on_progress:
                        try:
                            on_progress(msg[1])
                        except Exception:  # noqa: BLE001
                            log.warning("progress callback failed", exc_info=True)
                    continue
                proc.join(10)
                if kind == "ok":
                    return msg[1]
                log.error("child failed: %s\n%s", msg[1], msg[2])
                raise ChildError(msg[1])
            if should_stop and should_stop():
                raise ChildStopped("stop requested")
            if time.monotonic() > deadline:
                raise ChildTimeout(f"parsing took longer than {int(timeout_s)} s and was stopped")
            if not proc.is_alive():
                try:  # it may have sent its result just before exiting
                    msg = q.get(timeout=2)
                except queue_mod.Empty:
                    if should_stop and should_stop():  # e.g. SIGTERM reached the child too
                        raise ChildStopped("stop requested") from None
                    raise ChildError(f"parser process died (exit code {proc.exitcode}); "
                                     f"likely out of memory") from None
                if msg[0] == "ok":
                    return msg[1]
                if msg[0] == "error":
                    raise ChildError(msg[1])
    finally:
        _stop_child(proc)
        q.close()


def page_count_hint(path, ext: str) -> int | None:
    """Cheap page count for PDFs (pypdfium2 if available), used to scale the timeout."""
    if ext != ".pdf":
        return None
    try:
        import pypdfium2

        pdf = pypdfium2.PdfDocument(str(path))
        try:
            return len(pdf)
        finally:
            pdf.close()
    except Exception:  # noqa: BLE001
        return None
