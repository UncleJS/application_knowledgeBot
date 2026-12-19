# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Evaluate retrieval and answers against a gold question set, inside the pod.

    python -m eval.run [--questions PATH] [--k 6] [--no-rerank] [--model X] [--judge-model X]
                       [--collections all|name,name|id,id] [--json] [--out PATH]

Each line of the questions file (JSONL) holds: question, expected_filename, expected_pages
(optional list of ints) and key_facts (list of strings). Retrieval uses the same code as chat
(app.rag.pipeline: embed -> hybrid search -> rerank); answers use the same prompt and model call.
The local LLM then judges faithfulness, key-fact coverage and citations.

Output: a Markdown report on stdout (or JSON with --json); --out PATH also writes PATH.md and
PATH.json. Times are UTC, formatted yyyy-MM-dd HH:mm:ss.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
FAITHFULNESS = ("yes", "partial", "no")

JUDGE_PROMPT = """You grade answers produced by a document question-answering system. Be strict.
You get numbered context passages, a question, the system's answer and a numbered list of key facts.
1. faithfulness: is every claim in the answer supported by the passages? "yes", "partial" or "no".
2. key_facts_present: the numbers of the key facts that the answer states (meaning, not wording).
3. unsupported_claims: short quotes of claims not supported by the passages (empty list if none).
Reply with one JSON object only, e.g.
{"faithfulness": "yes", "key_facts_present": [1, 2], "unsupported_claims": []}"""


# ---------------------------------------------------------------- pure helpers (unit-tested)
def chunk_matches(chunk: dict[str, Any], expected_filename: str,
                  expected_pages: list[int] | None = None) -> bool:
    """Same file (case-insensitive) and, if pages are given and the chunk has pages, overlapping."""
    if (chunk.get("filename") or "").strip().lower() != expected_filename.strip().lower():
        return False
    if not expected_pages or not chunk.get("page_from"):
        return True
    lo, hi = chunk["page_from"], chunk.get("page_to") or chunk["page_from"]
    return any(lo <= p <= hi for p in expected_pages)


def first_hit_rank(chunks: list[dict[str, Any]], expected_filename: str,
                   expected_pages: list[int] | None = None) -> int | None:
    """1-based rank of the first matching chunk, or None."""
    for i, c in enumerate(chunks, start=1):
        if chunk_matches(c, expected_filename, expected_pages):
            return i
    return None


_CITE_RE = re.compile(r"\[(\d+(?:\s*,\s*\d+)*)\]")


def citation_check(answer: str, used: list[dict[str, Any]], expected_filename: str) -> dict[str, Any]:
    """Cited [n] must exist among the passages sent; report how many point to the expected file."""
    cited = sorted({int(n) for g in _CITE_RE.findall(answer) for n in g.split(",")})
    valid = [n for n in cited if 1 <= n <= len(used)]
    to_expected = [n for n in valid if chunk_matches(used[n - 1], expected_filename)]
    return {"cited": cited, "invalid": [n for n in cited if n not in valid],
            "to_expected_file": to_expected,
            "all_valid": len(valid) == len(cited),
            "cites_expected_file": bool(to_expected)}


def parse_judge(raw: str, n_facts: int) -> dict[str, Any]:
    """Pull the judge's JSON object out of its reply; tolerate chatter around it."""
    m = re.search(r"\{.*\}", raw or "", re.S)
    data: dict[str, Any] = {}
    if m:
        try:
            data = json.loads(m.group(0))
        except ValueError:
            data = {}
    verdict = str(data.get("faithfulness", "")).strip().lower()
    facts = []
    for x in data.get("key_facts_present") or []:
        try:
            n = int(x)
        except (TypeError, ValueError):
            continue
        if 1 <= n <= n_facts and n not in facts:
            facts.append(n)
    return {"faithfulness": verdict if verdict in FAITHFULNESS else "unparsed",
            "key_facts_present": sorted(facts),
            "unsupported_claims": [str(x)[:300] for x in (data.get("unsupported_claims") or [])][:10]}


def load_questions(path: Path) -> list[dict[str, Any]]:
    out = []
    for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        q = json.loads(line)
        if not q.get("question") or not q.get("expected_filename"):
            raise ValueError(f"{path}:{i}: needs 'question' and 'expected_filename'")
        q.setdefault("expected_pages", None)
        q.setdefault("key_facts", [])
        out.append(q)
    return out


def default_questions_path() -> Path:
    own = HERE / "questions.jsonl"
    return own if own.exists() else HERE / "questions.sample.jsonl"


def utc_stamp(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def summarize(results: list[dict[str, Any]], k: int) -> dict[str, Any]:
    n = len(results) or 1
    ranks = [r["rank"] for r in results]
    judged = [r for r in results if r["judge"]["faithfulness"] in FAITHFULNESS]
    facts_total = sum(len(r["key_facts"]) for r in results)
    facts_hit = sum(len(r["judge"]["key_facts_present"]) for r in results)
    answered = [r for r in results if not r["not_found"]]
    return {
        "questions": len(results),
        f"recall@{k}": round(sum(1 for x in ranks if x) / n, 3),
        "candidate_recall": round(sum(1 for r in results if r["candidate_rank"]) / n, 3),
        "mrr": round(sum(1 / x for x in ranks if x) / n, 3),
        "not_found": sum(1 for r in results if r["not_found"]),
        "faithful_yes": sum(1 for r in judged if r["judge"]["faithfulness"] == "yes"),
        "faithful_partial": sum(1 for r in judged if r["judge"]["faithfulness"] == "partial"),
        "faithful_no": sum(1 for r in judged if r["judge"]["faithfulness"] == "no"),
        "key_fact_coverage": round(facts_hit / facts_total, 3) if facts_total else None,
        "citations_all_valid": round(sum(1 for r in answered if r["citations"]["all_valid"])
                                     / (len(answered) or 1), 3),
        "citations_to_expected_file": round(sum(1 for r in answered
                                                if r["citations"]["cites_expected_file"])
                                            / (len(answered) or 1), 3),
        "avg_seconds": round(sum(r["seconds"] for r in results) / n, 1),
    }


def to_markdown(report: dict[str, Any]) -> str:
    c, s = report["config"], report["summary"]
    lines = [f"# Eval report {report['generated']} UTC", "",
             "| Setting | Value |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in c.items()]
    lines += ["", "## Summary", "", "| Metric | Value |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in s.items()]
    lines += ["", "## Questions", "",
              "| # | Question | Rank | Cand. rank | Faithful | Facts | Citations | s |",
              "|---|---|---|---|---|---|---|---|"]
    for i, r in enumerate(report["results"], start=1):
        q = r["question"].replace("|", "\\|")[:80]
        facts = f"{len(r['judge']['key_facts_present'])}/{len(r['key_facts'])}"
        cites = ("not found" if r["not_found"] else
                 ("ok" if r["citations"]["all_valid"] else f"invalid {r['citations']['invalid']}")
                 + (", expected file" if r["citations"]["cites_expected_file"] else ""))
        lines.append(f"| {i} | {q} | {r['rank'] or '-'} | {r['candidate_rank'] or '-'} | "
                     f"{r['judge']['faithfulness']} | {facts} | {cites} | {r['seconds']} |")
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- run
def _collection_ids(spec: str) -> list[int]:
    from app import db

    rows = db.fetch_all("SELECT id, name FROM collections")
    if spec.strip().lower() == "all":
        return [r["id"] for r in rows]
    wanted = {x.strip().lower() for x in spec.split(",") if x.strip()}
    return [r["id"] for r in rows if str(r["id"]) in wanted or r["name"].lower() in wanted]


async def _judge(judge_model: str, num_ctx: int, question: str, used: list[dict[str, Any]],
                 answer: str, key_facts: list[str]) -> dict[str, Any]:
    from app.rag import llm, prompt

    facts = "\n".join(f"{i}. {f}" for i, f in enumerate(key_facts, start=1)) or "(none)"
    msgs = [{"role": "system", "content": JUDGE_PROMPT},
            {"role": "user", "content": f"Context passages:\n\n{prompt.format_context(used)}\n\n---\n"
                                        f"Question: {question}\n\nAnswer:\n{answer}\n\n"
                                        f"Key facts:\n{facts}"}]
    raw = await llm.chat_once(judge_model, msgs, 0.0, num_ctx)
    return parse_judge(raw, len(key_facts))


async def evaluate(args: argparse.Namespace) -> dict[str, Any]:
    from starlette.concurrency import run_in_threadpool

    from app import db
    from app.rag import llm, pipeline, prompt, runtime

    await run_in_threadpool(db.wait_for_db)
    cfg = await run_in_threadpool(runtime.load)
    cfg = dataclasses.replace(
        cfg, top_k=args.k, llm_model=args.model or cfg.llm_model,
        rerank_enabled=False if args.no_rerank else cfg.rerank_enabled)
    judge_model = args.judge_model or cfg.llm_model
    coll_ids = await run_in_threadpool(_collection_ids, args.collections)
    qpath = Path(args.questions) if args.questions else default_questions_path()
    questions = load_questions(qpath)
    started = datetime.now(timezone.utc)

    results = []
    for i, q in enumerate(questions, start=1):
        print(f"[{i}/{len(questions)}] {q['question'][:80]}", file=sys.stderr, flush=True)
        t0 = time.monotonic()
        cands = await pipeline.candidates(cfg, q["question"], coll_ids)
        ranked = await pipeline.rank(cfg, q["question"], cands)
        msgs, used = prompt.build_prompt(q["question"], ranked, [], cfg.extra_instructions,
                                         cfg.num_ctx)
        if used:
            answer = await llm.chat_once(cfg.llm_model, msgs, cfg.temperature, cfg.num_ctx)
        else:
            answer = prompt.NOT_FOUND
        not_found = answer.strip() == prompt.NOT_FOUND
        judge = ({"faithfulness": "n/a", "key_facts_present": [], "unsupported_claims": []}
                 if not_found else
                 await _judge(judge_model, cfg.num_ctx, q["question"], used, answer, q["key_facts"]))
        results.append({
            "question": q["question"],
            "expected_filename": q["expected_filename"],
            "expected_pages": q["expected_pages"],
            "key_facts": q["key_facts"],
            "rank": first_hit_rank(ranked[:args.k], q["expected_filename"], q["expected_pages"]),
            "candidate_rank": first_hit_rank(cands, q["expected_filename"], q["expected_pages"]),
            "retrieved": [{"filename": c["filename"], "page_from": c.get("page_from"),
                           "page_to": c.get("page_to"),
                           "score": c.get("rerank_score", c.get("score"))} for c in ranked],
            "passages_sent": len(used),
            "answer": answer,
            "not_found": not_found,
            "citations": citation_check(answer, used, q["expected_filename"]),
            "judge": judge,
            "seconds": round(time.monotonic() - t0, 1),
        })

    finished = datetime.now(timezone.utc)
    return {
        "generated": utc_stamp(finished),
        "generated_UTC": finished.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "config": {
            "questions_file": str(qpath),
            "started": f"{utc_stamp(started)} UTC",
            "answer_model": cfg.llm_model,
            "judge_model": judge_model,
            "embed_model": f"{cfg.embed_model} ({cfg.embed_dim} dims)",
            "k": args.k,
            "rerank": cfg.rerank_enabled,
            "rerank_min_score": cfg.rerank_min_score,
            "num_ctx": cfg.num_ctx,
            "temperature": cfg.temperature,
            "collections": args.collections,
        },
        "summary": summarize(results, args.k),
        "results": results,
    }


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m eval.run", description=__doc__.split("\n\n")[0])
    p.add_argument("--questions", help="JSONL file (default: eval/questions.jsonl, else the sample)")
    p.add_argument("--k", type=int, default=6, help="passages per answer (default 6)")
    p.add_argument("--no-rerank", action="store_true", help="skip the cross-encoder reranker")
    p.add_argument("--model", help="answer model (default: the Settings value)")
    p.add_argument("--judge-model", help="judge model (default: the answer model)")
    p.add_argument("--collections", default="all", help="'all' or comma-separated names/ids")
    p.add_argument("--json", action="store_true", help="print JSON instead of Markdown")
    p.add_argument("--out", help="also write OUT.md and OUT.json (path inside the container)")
    args = p.parse_args(argv)
    args.k = max(1, min(args.k, 20))
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    report = asyncio.run(evaluate(args))
    md = to_markdown(report)
    if args.out:
        base = Path(args.out)
        base = base.with_suffix("") if base.suffix in (".md", ".json") else base
        base.parent.mkdir(parents=True, exist_ok=True)
        base.with_suffix(".md").write_text(md, encoding="utf-8")
        base.with_suffix(".json").write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                             encoding="utf-8")
        print(f"wrote {base.with_suffix('.md')} and {base.with_suffix('.json')}", file=sys.stderr)
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.json else md)
    return 0


if __name__ == "__main__":
    sys.exit(main())
