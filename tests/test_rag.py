# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""RAG unit tests: token budget, citation stripping, reranking, vector over-fetch, eval helpers.
No database or model server needed."""

from app.rag import llm, prompt, rerank, runtime
from app.rag.retrieve import CANDIDATES, VECTOR_LIMIT_MAX, vector_limit
from eval.run import chunk_matches, citation_check, first_hit_rank, parse_judge


def _chunk(i: int, text: str = "", filename: str = "a.pdf", page: int | None = 1) -> dict:
    return {"id": i, "document_id": 1, "filename": filename, "page_from": page, "page_to": page,
            "heading": "", "text": text or f"passage {i} " + "word " * 50, "mime": ""}


# ---------------------------------------------------------------- token budget
def test_budget_fits_everything_when_small():
    chunks = [_chunk(i) for i in range(1, 4)]
    hist = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "hello"}]
    msgs, used = prompt.build_prompt("q?", chunks, hist, num_ctx=16384)
    assert used == chunks
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]


def test_budget_drops_history_before_passages():
    chunks = [_chunk(i, "x" * 700) for i in range(1, 4)]     # ~200 tokens each
    hist = [{"role": "user", "content": "h" * 1900}, {"role": "assistant", "content": "a" * 1900}]
    sys_tokens = prompt.estimate_tokens(prompt.SYSTEM_PROMPT)
    # room for system + question + all passages, but not the history
    num_ctx = prompt.ANSWER_RESERVE + sys_tokens + 3 * 230 + 150
    msgs, used = prompt.build_prompt("What?", chunks, hist, num_ctx=num_ctx)
    assert len(used) == 3
    assert [m["role"] for m in msgs] == ["system", "user"]
    assert msgs[0]["content"].startswith(prompt.SYSTEM_PROMPT[:40])
    assert msgs[-1]["content"].endswith("Question: What?")


def test_budget_then_drops_lowest_ranked_passages():
    chunks = [_chunk(i, "x" * 3500) for i in range(1, 6)]    # ~1000 tokens each
    hist = [{"role": "user", "content": "old question"}]
    msgs, used = prompt.build_prompt("Q", chunks, hist, num_ctx=4096)
    assert 1 <= len(used) < 5
    assert [c["id"] for c in used] == list(range(1, len(used) + 1))  # best ones kept, in order
    assert [m["role"] for m in msgs] == ["system", "user"]            # history went first
    total = sum(prompt.estimate_tokens(m["content"]) + prompt.MESSAGE_OVERHEAD for m in msgs)
    assert total <= 4096 - prompt.ANSWER_RESERVE
    assert f"[{len(used)}]" in msgs[-1]["content"] and f"[{len(used) + 1}]" not in msgs[-1]["content"]


def test_budget_truncates_single_huge_passage_and_keeps_question():
    msgs, used = prompt.build_prompt("Q?", [_chunk(1, "y" * 50000)], [], num_ctx=2048)
    assert len(used) == 1 and len(used[0]["text"]) < 50000
    assert msgs[-1]["content"].endswith("Question: Q?")


def test_build_messages_still_returns_messages():
    msgs = prompt.build_messages("Q", [_chunk(1)], [])
    assert msgs[0]["role"] == "system" and msgs[-1]["role"] == "user"


# ---------------------------------------------------------------- citations in history
def test_strip_citations():
    assert prompt.strip_citations("Alpha [1]. Beta [2, 3][4] end") == "Alpha. Beta end"
    assert prompt.strip_citations("list [a] stays, [12] goes") == "list [a] stays, goes"


def test_history_citations_removed_in_prompts():
    hist = [{"role": "assistant", "content": "It is 5 [1][2]."}]
    msgs, _ = prompt.build_prompt("and?", [_chunk(1)], hist)
    assert msgs[1]["content"] == "It is 5."
    cond = prompt.condense_messages(hist, "and?")
    assert "[1]" not in cond[1]["content"]


# ---------------------------------------------------------------- reranker
def test_rerank_orders_by_score_and_keeps_top_k():
    chunks = [_chunk(i, f"text {i}") for i in range(1, 6)]
    scores = {1: 0.1, 2: 0.9, 3: 0.5, 4: 0.7, 5: 0.2}
    fake = lambda q, texts: [scores[int(t.split()[-1])] for t in texts]  # noqa: E731
    out, ok = rerank.rerank("q", chunks, top_k=3, min_score=0.0, scorer=fake)
    assert ok and [c["id"] for c in out] == [2, 4, 3]
    assert out[0]["rerank_score"] == 0.9


def test_rerank_min_score_cutoff():
    chunks = [_chunk(i, f"text {i}") for i in range(1, 4)]
    out, ok = rerank.rerank("q", chunks, 3, min_score=0.5, scorer=lambda q, t: [0.6, 0.1, 0.4])
    assert ok and [c["id"] for c in out] == [1]
    out, ok = rerank.rerank("q", chunks, 3, min_score=0.5, scorer=lambda q, t: [0.01] * 3)
    assert ok and out == []          # nothing relevant -> NOT_FOUND without the LLM


def test_rerank_falls_back_when_model_unavailable():
    chunks = [_chunk(i) for i in range(1, 6)]

    def broken(_q, _t):
        raise RuntimeError("model not found")
    out, ok = rerank.rerank("q", chunks, 2, min_score=0.9, scorer=broken)
    assert not ok and [c["id"] for c in out] == [1, 2]


def test_rerank_passage_text_includes_heading():
    assert rerank.passage_text({"heading": "H", "text": "body"}) == "H\nbody"


# ---------------------------------------------------------------- vector over-fetch
def test_vector_limit():
    assert vector_limit(40, 100, 100) == 40           # all collections allowed
    assert vector_limit(40, 0, 0) == 40               # empty index
    assert vector_limit(40, 50, 100) == 80            # half the chunks
    assert vector_limit(40, 1, 1_000_000) == VECTOR_LIMIT_MAX   # tiny share is capped
    assert vector_limit(40, 30, 1000) == 1000         # 3 % -> 1334, capped
    assert vector_limit(CANDIDATES, 900, 1000) >= CANDIDATES


# ---------------------------------------------------------------- settings / models
def test_parse_config_defaults_and_clamps():
    c = runtime.parse_config({"num_ctx": "999999", "top_k": "50", "rerank_enabled": "0",
                              "rerank_min_score": "2", "embed_model": "qwen3-embedding:0.6b",
                              "embed_dim": "1024"})
    assert c.num_ctx == runtime.NUM_CTX_MAX and c.top_k == 20
    assert not c.rerank_enabled and c.rerank_min_score == 1.0
    assert c.embed_model == "qwen3-embedding:0.6b" and not c.embed_switching
    d = runtime.parse_config({})
    assert d.num_ctx == 16384 and d.rerank_enabled and d.rerank_min_score == 0.05


def test_answer_models_exclude_embedders():
    models = ["bge-m3:latest", "qwen3:8b", "qwen3-embedding:0.6b", "granite4.2:8b",
              "nomic-embed-text:latest"]
    assert llm.answer_models(models) == ["qwen3:8b", "granite4.2:8b"]
    assert "bge-m3:latest" in llm.embedding_models(models)


# ---------------------------------------------------------------- eval helpers
def test_eval_rank_and_citations():
    chunks = [_chunk(1, filename="b.pdf"), _chunk(2, filename="A.PDF", page=4), _chunk(3)]
    assert first_hit_rank(chunks, "a.pdf") == 2
    assert first_hit_rank(chunks, "a.pdf", [9]) is None
    assert chunk_matches({"filename": "x.docx", "page_from": None}, "x.docx", [3])
    cc = citation_check("See [2] and [7].", chunks, "a.pdf")
    assert cc["invalid"] == [7] and cc["to_expected_file"] == [2] and not cc["all_valid"]


def test_parse_judge():
    j = parse_judge('Sure: {"faithfulness": "Partial", "key_facts_present": [2, 9, "1"]}', 3)
    assert j["faithfulness"] == "partial" and j["key_facts_present"] == [1, 2]
    assert parse_judge("no json", 2)["faithfulness"] == "unparsed"
