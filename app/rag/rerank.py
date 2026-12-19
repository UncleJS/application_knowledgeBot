# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Cross-encoder reranking (BAAI/bge-reranker-v2-m3, in-process on CPU).

The model is baked into the image's Hugging Face cache and loaded lazily, once, on first use.
Scores are sigmoid outputs in 0..1. If the model can't be loaded, the failure is logged once and
callers fall back to the hybrid (RRF) order, so chat keeps working.
"""

from __future__ import annotations

import logging
import os
import threading
from collections.abc import Callable
from typing import Any

log = logging.getLogger(__name__)

MODEL_ID = os.environ.get("KBOT_RERANK_MODEL", "BAAI/bge-reranker-v2-m3")
MAX_LENGTH = 512
BATCH_SIZE = 16

Scorer = Callable[[str, list[str]], list[float]]

_lock = threading.Lock()
_model: Any = None
_failed = False


def _load() -> Any:
    from sentence_transformers import CrossEncoder

    try:
        return CrossEncoder(MODEL_ID, device="cpu", max_length=MAX_LENGTH)
    except TypeError:  # newer sentence-transformers spell it differently
        model = CrossEncoder(MODEL_ID, device="cpu")
        try:
            model.max_length = MAX_LENGTH
        except Exception:  # noqa: BLE001
            pass
        return model


def get_model() -> Any | None:
    """The shared CrossEncoder, or None if it can't be loaded (logged once)."""
    global _model, _failed
    if _model is not None or _failed:
        return _model
    with _lock:
        if _model is None and not _failed:
            try:
                _model = _load()
                log.info("reranker %s loaded", MODEL_ID)
            except Exception:  # noqa: BLE001
                _failed = True
                log.exception("reranker %s could not be loaded; using hybrid order", MODEL_ID)
    return _model


def default_scorer(query: str, texts: list[str]) -> list[float]:
    model = get_model()
    if model is None:
        raise RuntimeError("reranker unavailable")
    scores = model.predict([(query, t) for t in texts], batch_size=BATCH_SIZE,
                           show_progress_bar=False)
    return [float(x) for x in scores]


def passage_text(chunk: dict[str, Any]) -> str:
    heading = (chunk.get("heading") or "").strip()
    body = (chunk.get("text") or "").strip()
    return f"{heading}\n{body}" if heading else body


def rerank(query: str, chunks: list[dict[str, Any]], top_k: int, min_score: float = 0.0,
           scorer: Scorer | None = None) -> tuple[list[dict[str, Any]], bool]:
    """Reorder `chunks` (best first) by cross-encoder score and keep `top_k`.

    Passages scoring below `min_score` are dropped; an empty list then means "nothing relevant"
    (answer NOT_FOUND without calling the LLM). Returns (chunks, reranked). If scoring fails,
    returns the first `top_k` in their incoming order with reranked=False.
    """
    if not chunks:
        return [], False
    try:
        scores = (scorer or default_scorer)(query, [passage_text(c) for c in chunks])
        if len(scores) != len(chunks):
            raise RuntimeError(f"reranker returned {len(scores)} scores for {len(chunks)} passages")
    except Exception as exc:  # noqa: BLE001
        if scorer is not None or not _failed:
            log.warning("reranking failed (%s); using hybrid order", exc)
        return chunks[:top_k], False
    ranked = sorted(zip(chunks, scores), key=lambda cs: -cs[1])
    out = [{**c, "rerank_score": round(s, 4)} for c, s in ranked if s >= min_score]
    return out[:top_k], True
