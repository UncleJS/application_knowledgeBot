# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Prompt construction for grounded, cited answers."""

from __future__ import annotations

import math
import re
from typing import Any

NOT_FOUND = "I couldn't find that in the documents."

SYSTEM_PROMPT = f"""You are a knowledge assistant that answers questions using ONLY the numbered \
context passages provided from the user's document library.

Rules:
- Base every statement on the context passages. Do not use outside knowledge.
- Cite the passages you used inline with their numbers in square brackets, e.g. [1] or [2][3].
- If the passages do not contain the answer, reply exactly: "{NOT_FOUND}"
- Be concise and precise. Use Markdown lists or tables when they help.
- Answer in the same language as the question."""

CONDENSE_PROMPT = """Rewrite the user's latest message as a single standalone search question \
that can be understood without the conversation. Keep names, numbers and key terms. \
Reply with the question only."""


def page_label(page_from: int | None, page_to: int | None) -> str:
    if not page_from:
        return ""
    if page_to and page_to != page_from:
        return f"pp. {page_from}-{page_to}"
    return f"p. {page_from}"


def format_context(chunks: list[dict[str, Any]]) -> str:
    parts = []
    for n, c in enumerate(chunks, start=1):
        meta = ", ".join(x for x in (c["filename"], page_label(c.get("page_from"), c.get("page_to"))) if x)
        if c.get("heading"):
            meta += f" — {c['heading']}"
        parts.append(f"[{n}] ({meta})\n{c['text'].strip()}")
    return "\n\n".join(parts)


# ---------------------------------------------------------------- token budget
ANSWER_RESERVE = 1024     # tokens kept free for the model's answer
MESSAGE_OVERHEAD = 8      # chat-template tokens per message (role markers etc.)
CHARS_PER_TOKEN = 3.5     # conservative for mixed prose; swap estimate_tokens for a tokenizer
DEFAULT_NUM_CTX = 16384

_OLD_CITE_RE = re.compile(r"[ \t]?\[\d+(?:\s*,\s*\d+)*\]")


def estimate_tokens(text: str) -> int:
    return math.ceil(len(text) / CHARS_PER_TOKEN)


def strip_citations(text: str) -> str:
    """Remove [n] / [n, m] markers: in history they point at passages the model can't see."""
    return _OLD_CITE_RE.sub("", text)


def _system_prompt(extra_instructions: str) -> str:
    system = SYSTEM_PROMPT
    if extra_instructions.strip():
        system += "\n\nAdditional instructions from the administrator:\n" + extra_instructions.strip()
    return system


def _user_turn(question: str, chunks: list[dict[str, Any]]) -> str:
    return f"Context passages:\n\n{format_context(chunks)}\n\n---\nQuestion: {question}"


def _msgs_tokens(msgs: list[dict[str, str]], estimate) -> int:
    return sum(estimate(m["content"]) + MESSAGE_OVERHEAD for m in msgs)


def build_prompt(question: str, chunks: list[dict[str, Any]], history: list[dict[str, str]],
                 extra_instructions: str = "", num_ctx: int = DEFAULT_NUM_CTX,
                 estimate=estimate_tokens) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
    """Build the chat messages so they fit in `num_ctx` minus ANSWER_RESERVE.

    The system prompt and the question are always sent. When over budget, the oldest history
    turns go first, then the lowest-ranked passages (chunks are best first). The last remaining
    passage is truncated rather than dropped. Returns (messages, passages actually sent): number
    sources from the second value so [n] in the answer matches what the model saw.
    """
    budget = max(num_ctx - ANSWER_RESERVE, 256)
    system = {"role": "system", "content": _system_prompt(extra_instructions)}
    hist = [{"role": h["role"], "content": strip_citations(h["content"])[:2000]}
            for h in history[-4:]]
    used = list(chunks)

    def assemble() -> list[dict[str, str]]:
        return [system, *hist, {"role": "user", "content": _user_turn(question, used)}]

    msgs = assemble()
    while _msgs_tokens(msgs, estimate) > budget and hist:
        hist.pop(0)
        msgs = assemble()
    while _msgs_tokens(msgs, estimate) > budget and len(used) > 1:
        used.pop()
        msgs = assemble()
    over = _msgs_tokens(msgs, estimate) - budget
    if over > 0 and used:
        c = used[0]
        keep = max(len(c["text"]) - math.ceil(over * CHARS_PER_TOKEN) - 16, 200)
        used[0] = {**c, "text": c["text"][:keep].rstrip() + " …"}
        msgs = assemble()
    return msgs, used


def build_messages(question: str, chunks: list[dict[str, Any]], history: list[dict[str, str]],
                   extra_instructions: str = "", num_ctx: int = DEFAULT_NUM_CTX) -> list[dict[str, str]]:
    return build_prompt(question, chunks, history, extra_instructions, num_ctx)[0]


def condense_messages(history: list[dict[str, str]], question: str) -> list[dict[str, str]]:
    convo = "\n".join(f"{h['role']}: {strip_citations(h['content'])[:800]}" for h in history[-6:])
    return [
        {"role": "system", "content": CONDENSE_PROMPT},
        {"role": "user", "content": f"Conversation:\n{convo}\n\nLatest message: {question}"},
    ]


def sources_payload(chunks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    for n, c in enumerate(chunks, start=1):
        snippet = " ".join(c["text"].split())
        out.append({
            "n": n,
            "chunk_id": c["id"],
            "document_id": c["document_id"],
            "filename": c["filename"],
            "page_from": c.get("page_from"),
            "page_to": c.get("page_to"),
            "page_label": page_label(c.get("page_from"), c.get("page_to")),
            "heading": c.get("heading") or "",
            "snippet": snippet[:400] + ("…" if len(snippet) > 400 else ""),
            "is_pdf": (c.get("mime") == "application/pdf" or c["filename"].lower().endswith(".pdf")),
        })
    return out


_CITE_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")


def cited_sources(answer: str, sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep only the sources the answer cites as [n] (or [n, m]); numbering is preserved."""
    cited = {int(n) for group in _CITE_RE.findall(answer) for n in group.split(",")}
    return [s for s in sources if s["n"] in cited]
