# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Prompt construction for grounded, cited answers."""

from __future__ import annotations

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


def build_messages(question: str, chunks: list[dict[str, Any]], history: list[dict[str, str]],
                   extra_instructions: str = "") -> list[dict[str, str]]:
    system = SYSTEM_PROMPT
    if extra_instructions.strip():
        system += "\n\nAdditional instructions from the administrator:\n" + extra_instructions.strip()
    msgs: list[dict[str, str]] = [{"role": "system", "content": system}]
    for h in history[-4:]:
        msgs.append({"role": h["role"], "content": h["content"][:2000]})
    msgs.append({
        "role": "user",
        "content": f"Context passages:\n\n{format_context(chunks)}\n\n---\nQuestion: {question}",
    })
    return msgs


def condense_messages(history: list[dict[str, str]], question: str) -> list[dict[str, str]]:
    convo = "\n".join(f"{h['role']}: {h['content'][:800]}" for h in history[-6:])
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
