# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""RAG settings stored in the `settings` table (admin-editable), with env-based defaults.

The embedding model and its dimension are recorded in the DB (`embed_model`, `embed_dim`) and are
authoritative: env vars KBOT_EMBED_MODEL / KBOT_EMBED_DIM only seed a fresh install. While an
embedding-model switch is running, `embed_switching` holds "1".
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app import db
from app.config import get_settings

log = logging.getLogger(__name__)

DEFAULT_TOP_K = 6
DEFAULT_TEMPERATURE = 0.2
DEFAULT_NUM_CTX = 16384
NUM_CTX_MIN, NUM_CTX_MAX = 2048, 131072
# bge-reranker-v2-m3 scores pass through a sigmoid (0..1). 0.05 only drops passages the reranker
# is confident are unrelated; raise it (e.g. 0.2) for stricter "not found" behaviour.
DEFAULT_RERANK_MIN_SCORE = 0.05


class EmbedSwitchInProgress(RuntimeError):
    def __init__(self) -> None:
        super().__init__("The embedding model is being switched and the library is being "
                         "re-indexed; try again in a few minutes.")


def clamp_num_ctx(value: int) -> int:
    return max(NUM_CTX_MIN, min(int(value), NUM_CTX_MAX))


def _f(raw: str | None, default: float) -> float:
    try:
        return float(raw) if raw not in (None, "") else default
    except ValueError:
        return default


def _i(raw: str | None, default: int) -> int:
    try:
        return int(raw) if raw not in (None, "") else default
    except ValueError:
        return default


@dataclass(frozen=True)
class RagConfig:
    llm_model: str
    top_k: int
    temperature: float
    extra_instructions: str
    num_ctx: int
    rerank_enabled: bool
    rerank_min_score: float
    embed_model: str
    embed_dim: int
    embed_switching: bool


def parse_config(rows: dict[str, str | None]) -> RagConfig:
    """Build a RagConfig from raw settings rows (missing keys fall back to env/defaults)."""
    s = get_settings()
    return RagConfig(
        llm_model=(rows.get("llm_model") or s.llm_model).strip(),
        top_k=max(1, min(_i(rows.get("top_k"), DEFAULT_TOP_K), 20)),
        temperature=max(0.0, min(_f(rows.get("temperature"), DEFAULT_TEMPERATURE), 1.5)),
        extra_instructions=rows.get("extra_instructions") or "",
        num_ctx=clamp_num_ctx(_i(rows.get("num_ctx"), DEFAULT_NUM_CTX)),
        rerank_enabled=(rows.get("rerank_enabled") or "1") == "1",
        rerank_min_score=max(0.0, min(_f(rows.get("rerank_min_score"), DEFAULT_RERANK_MIN_SCORE), 1.0)),
        embed_model=(rows.get("embed_model") or s.embed_model).strip(),
        embed_dim=_i(rows.get("embed_dim"), s.embed_dim),
        embed_switching=(rows.get("embed_switching") or "0") == "1",
    )


def load() -> RagConfig:
    """Read every setting in one query (sync: call via run_in_threadpool from async code)."""
    rows = {r["key"]: r["value"] for r in db.fetch_all("SELECT `key`, value FROM settings")}
    return parse_config(rows)


def embed_config() -> tuple[str, int, bool]:
    """(embed_model, embed_dim, switching) as recorded in the DB."""
    c = load()
    return c.embed_model, c.embed_dim, c.embed_switching


def warn_if_env_differs(embed_model: str) -> None:
    env = get_settings().embed_model
    if env and env != embed_model:
        log.warning("KBOT_EMBED_MODEL=%s is ignored: the index was built with %s (DB setting). "
                    "Use 'Switch embedding model' on the Settings page to change it.",
                    env, embed_model)
