# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Unit tests that need no database or model server."""

from datetime import datetime

from app import auth
from app.db import iso_utc
from app.ingest.chunk import split_text
from app.rag import prompt
from app.rag.retrieve import rrf_merge


def test_rrf_prefers_items_ranked_high_in_both_lists():
    merged = rrf_merge([[1, 2, 3], [3, 1, 4]])
    ids = [i for i, _ in merged]
    assert ids[0] == 1          # rank 1 + rank 2
    assert set(ids) == {1, 2, 3, 4}
    assert ids.index(3) < ids.index(2)  # 3 appears in both lists


def test_rrf_empty():
    assert rrf_merge([[], []]) == []


def test_split_text_respects_max_and_overlaps():
    text = "\n\n".join(f"Paragraph {i} " + "word " * 60 for i in range(20))
    chunks = split_text(text, heading="Title", max_chars=800, overlap=100)
    assert len(chunks) > 3
    assert all(len(c.text) <= 800 + 100 + 2 for c in chunks)
    assert all(c.embed_text.startswith("Title\n") for c in chunks)
    # overlap: the end of chunk n shows up at the start of chunk n+1
    tail = chunks[0].text[-40:].split(" ", 1)[1]
    assert tail[:20] in chunks[1].text


def test_split_text_hard_splits_giant_paragraph():
    chunks = split_text("x" * 5000, max_chars=1000, overlap=0)
    assert len(chunks) >= 5


def test_page_label():
    assert prompt.page_label(None, None) == ""
    assert prompt.page_label(3, 3) == "p. 3"
    assert prompt.page_label(3, 5) == "pp. 3-5"


def test_build_messages_numbers_context_and_keeps_rules():
    chunks = [
        {"id": 1, "document_id": 9, "filename": "a.pdf", "page_from": 2, "page_to": 2,
         "heading": "Intro", "text": "Alpha text", "mime": "application/pdf"},
        {"id": 2, "document_id": 9, "filename": "b.docx", "page_from": None, "page_to": None,
         "heading": "", "text": "Beta text", "mime": ""},
    ]
    msgs = prompt.build_messages("What is alpha?", chunks, [{"role": "user", "content": "hi"}], "Be brief.")
    assert msgs[0]["role"] == "system" and prompt.NOT_FOUND in msgs[0]["content"]
    assert "Be brief." in msgs[0]["content"]
    last = msgs[-1]["content"]
    assert "[1] (a.pdf, p. 2 — Intro)" in last and "[2] (b.docx)" in last
    assert last.endswith("Question: What is alpha?")
    src = prompt.sources_payload(chunks)
    assert src[0]["n"] == 1 and src[0]["is_pdf"] and not src[1]["is_pdf"]


def test_password_hash_roundtrip():
    h = auth.hash_password("correct horse battery")
    assert auth.verify_password(h, "correct horse battery")
    assert not auth.verify_password(h, "wrong")
    assert not auth.verify_password("not-a-hash", "x")
    assert auth.validate_new_password("short")
    assert auth.validate_new_password("long enough pw") is None


def test_rate_limiter():
    rl = auth.RateLimiter(limit=3, window=60)
    assert all(rl.hit("ip") for _ in range(3))
    assert not rl.hit("ip")
    rl.reset("ip")
    assert rl.hit("ip")


def test_iso_utc():
    assert iso_utc(datetime(2026, 11, 8, 14, 5, 9)) == "2026-11-08T14:05:09Z"
    assert iso_utc(None) is None


def test_cited_sources():
    srcs = [{"n": i} for i in range(1, 7)]
    assert [s["n"] for s in prompt.cited_sources("A [1]. B [3, 5][2].", srcs)] == [1, 2, 3, 5]
    assert prompt.cited_sources(prompt.NOT_FOUND, srcs) == []
