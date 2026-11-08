# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Chunk records and a plain-text splitter for formats Docling doesn't handle (txt, eml)."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class Chunk:
    text: str             # text shown to the LLM and the user
    embed_text: str       # text that gets embedded (heading path + text)
    heading: str = ""
    page_from: int | None = None
    page_to: int | None = None


def split_text(text: str, heading: str = "", max_chars: int = 1800, overlap: int = 200) -> list[Chunk]:
    """Split on paragraph boundaries into chunks of at most ~max_chars, with overlap."""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    pieces: list[str] = []
    for p in paras:  # hard-split giant paragraphs
        while len(p) > max_chars:
            cut = p.rfind(" ", 0, max_chars)
            cut = cut if cut > max_chars // 2 else max_chars
            pieces.append(p[:cut].strip())
            p = p[cut:].strip()
        if p:
            pieces.append(p)

    chunks: list[str] = []
    cur = ""
    for p in pieces:
        if cur and len(cur) + len(p) + 2 > max_chars:
            chunks.append(cur)
            tail = cur[-overlap:]
            sp = tail.find(" ")
            cur = (tail[sp + 1:] if sp >= 0 else tail) + "\n\n" + p
        else:
            cur = f"{cur}\n\n{p}" if cur else p
    if cur:
        chunks.append(cur)

    prefix = f"{heading}\n" if heading else ""
    return [Chunk(text=c, embed_text=prefix + c, heading=heading) for c in chunks]
