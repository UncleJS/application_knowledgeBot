# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Thin Ollama HTTP client: embeddings (sync for the worker, async for the app) and chat."""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator
from typing import Any

import httpx

from app.config import get_settings

_THINK_RE = re.compile(r"<think>.*?</think>\s*", re.S)
DEFAULT_NUM_CTX = 16384
# Name fragments of embedding / reranker models: never offered as answer models.
_EMBED_HINTS = ("embed", "minilm", "rerank")


class OllamaError(RuntimeError):
    pass


def _base() -> str:
    return get_settings().ollama_url.rstrip("/")


def is_embedding_model(name: str) -> bool:
    n = name.lower()
    base = n.rsplit("/", 1)[-1]
    return any(h in n for h in _EMBED_HINTS) or base.startswith("bge")


def answer_models(models: list[str]) -> list[str]:
    """Installed Ollama models that can write answers (embedding/reranker models removed)."""
    return [m for m in models if not is_embedding_model(m)]


def embedding_models(models: list[str]) -> list[str]:
    return [m for m in models if is_embedding_model(m)]


def _check_dims(vectors: list[list[float]], dim: int | None, model: str) -> list[list[float]]:
    """`dim` is the dimension recorded in the DB (settings.embed_dim); None skips the check."""
    if dim is None:
        return vectors
    for v in vectors:
        if len(v) != dim:
            raise OllamaError(f"embedding model {model} returned {len(v)} dims but the index "
                              f"holds {dim}-dim vectors; use 'Switch embedding model' in Settings")
    return vectors


def embed(texts: list[str], model: str | None = None, dim: int | None = None) -> list[list[float]]:
    """Sync embedding (worker). Pass the DB-recorded model and dim (app.rag.runtime)."""
    model = model or get_settings().embed_model
    r = httpx.post(f"{_base()}/api/embed", json={"model": model, "input": texts}, timeout=600)
    if r.status_code != 200:
        raise OllamaError(f"embed failed ({r.status_code}): {r.text[:300]}")
    return _check_dims(r.json()["embeddings"], dim, model)


async def aembed(texts: list[str], model: str | None = None,
                 dim: int | None = None) -> list[list[float]]:
    model = model or get_settings().embed_model
    async with httpx.AsyncClient(timeout=120) as client:
        r = await client.post(f"{_base()}/api/embed", json={"model": model, "input": texts})
    if r.status_code != 200:
        raise OllamaError(f"embed failed ({r.status_code}): {r.text[:300]}")
    return _check_dims(r.json()["embeddings"], dim, model)


async def probe_embed_dim(model: str) -> int:
    """Embed a probe sentence with `model`; returns its output dimension (model must be pulled)."""
    vecs = await aembed(["dimension probe"], model=model, dim=None)
    if not vecs or not vecs[0]:
        raise OllamaError(f"{model} returned no embedding")
    return len(vecs[0])


def _payload(model: str, messages: list[dict[str, str]], temperature: float, stream: bool,
             think: bool | None, num_ctx: int | None = None) -> dict[str, Any]:
    # Keep num_ctx identical across calls for one model: Ollama reloads the model when it changes.
    p: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "stream": stream,
        "options": {"temperature": temperature, "num_ctx": int(num_ctx or DEFAULT_NUM_CTX)},
    }
    if think is False:
        p["think"] = False  # turn off "thinking" output on reasoning models (qwen3, ...)
    return p


def _rejects_think(status: int, body: str) -> bool:
    return status == 400 and "think" in body.lower()


async def chat_stream(model: str, messages: list[dict[str, str]],
                      temperature: float = 0.2, num_ctx: int | None = None) -> AsyncIterator[str]:
    """Yield answer text pieces as Ollama streams them."""
    timeout = httpx.Timeout(connect=10, read=600, write=30, pool=10)
    async with httpx.AsyncClient(timeout=timeout) as client:
        for think in (False, None):  # retry without `think` for models that reject it
            async with client.stream("POST", f"{_base()}/api/chat",
                                     json=_payload(model, messages, temperature, True, think,
                                                   num_ctx)) as r:
                if r.status_code != 200:
                    body = (await r.aread()).decode(errors="replace")
                    if think is False and _rejects_think(r.status_code, body):
                        continue
                    raise OllamaError(f"chat failed ({r.status_code}): {body[:300]}")
                async for line in r.aiter_lines():
                    if not line.strip():
                        continue
                    data = json.loads(line)
                    if data.get("error"):
                        raise OllamaError(data["error"])
                    piece = (data.get("message") or {}).get("content") or ""
                    if piece:
                        yield piece
                    if data.get("done"):
                        return
                return


async def chat_once(model: str, messages: list[dict[str, str]], temperature: float = 0.0,
                    num_ctx: int | None = None) -> str:
    async with httpx.AsyncClient(timeout=300) as client:
        for think in (False, None):
            r = await client.post(f"{_base()}/api/chat",
                                  json=_payload(model, messages, temperature, False, think, num_ctx))
            if r.status_code == 200:
                content = (r.json().get("message") or {}).get("content") or ""
                return _THINK_RE.sub("", content).strip()
            if think is False and _rejects_think(r.status_code, r.text):
                continue
            raise OllamaError(f"chat failed ({r.status_code}): {r.text[:300]}")
    return ""


async def health() -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=5) as client:
        r = await client.get(f"{_base()}/api/tags")
        r.raise_for_status()
        return {"models": sorted(m["name"] for m in r.json().get("models", []))}
