# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Retrieval steps shared by the chat endpoint and the eval harness, so both measure the same
code path: condense -> embed -> hybrid search (~40 candidates) -> rerank -> top_k."""

from __future__ import annotations

from typing import Any

from starlette.concurrency import run_in_threadpool

from app.rag import llm, prompt, rerank, retrieve, runtime
from app.rag.runtime import EmbedSwitchInProgress, RagConfig


async def condense(cfg: RagConfig, history: list[dict[str, str]], question: str) -> str:
    """Rewrite a follow-up question as a standalone search query (no-op without history)."""
    if not history:
        return question
    condensed = await llm.chat_once(cfg.llm_model, prompt.condense_messages(history, question),
                                    num_ctx=cfg.num_ctx)
    first = condensed.strip().splitlines()[0].strip() if condensed.strip() else ""
    return first or question


async def candidates(cfg: RagConfig, query: str, coll_ids: list[int],
                     use_rerank: bool | None = None) -> list[dict[str, Any]]:
    """Hybrid search. Fetches CANDIDATES when reranking will follow, else just top_k.

    The embedding model/dimension are re-read from the DB here rather than trusted from `cfg`
    (loaded at request start), and checked again after the search: if a model switch started or
    completed in between, the query vector may not match the index, so EmbedSwitchInProgress is
    raised instead of returning wrong results. A DB error during the search (e.g. a dimension
    mismatch while the index is being rebuilt) is mapped the same way when a switch is running.
    """
    model, dim, switching = await run_in_threadpool(runtime.embed_config)
    if switching:
        raise EmbedSwitchInProgress()
    use_rerank = cfg.rerank_enabled if use_rerank is None else use_rerank
    vec = (await llm.aembed([query], model=model, dim=dim))[0]
    n = max(retrieve.CANDIDATES, cfg.top_k) if use_rerank else cfg.top_k
    try:
        found = await run_in_threadpool(retrieve.search, vec, query, coll_ids, n)
    except Exception:
        if await _switch_since(model, dim):
            raise EmbedSwitchInProgress() from None
        raise
    if await _switch_since(model, dim):
        raise EmbedSwitchInProgress()
    return found


async def _switch_since(model: str, dim: int) -> bool:
    """True if a switch is running now, or the model/dim differ from those used for the query."""
    try:
        now_model, now_dim, now_switching = await run_in_threadpool(runtime.embed_config)
    except Exception:  # noqa: BLE001
        return False  # cannot tell; let the caller's original outcome stand
    return now_switching or now_model != model or int(now_dim) != int(dim)


async def rank(cfg: RagConfig, query: str, cands: list[dict[str, Any]],
               use_rerank: bool | None = None, top_k: int | None = None) -> list[dict[str, Any]]:
    """Rerank candidates and keep top_k. An empty result means nothing passed the cutoff."""
    use_rerank = cfg.rerank_enabled if use_rerank is None else use_rerank
    k = top_k or cfg.top_k
    if not use_rerank or not cands:
        return cands[:k]
    ranked, _ok = await run_in_threadpool(rerank.rerank, query, cands, k, cfg.rerank_min_score)
    return ranked
