# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Chat page, conversation API and the streaming (SSE) answer endpoint."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import anyio

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.rag import llm, pipeline, prompt, retrieve, runtime
from app.web import render

router = APIRouter()
log = logging.getLogger("kbot.chat")


class ChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=4000)
    conversation_id: int | None = None


def _sse(event: str, data: Any) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _own_conversation(conv_id: int, user_id: int) -> dict | None:
    return db.fetch_one("SELECT id, title FROM conversations WHERE id = :c AND user_id = :u",
                        c=conv_id, u=user_id)


@router.get("/")
async def chat_page(request: Request, _user=Depends(auth.current_user)):
    return render(request, "chat.html")


@router.get("/api/conversations")
async def list_conversations(user=Depends(auth.current_user)):
    rows = await run_in_threadpool(
        db.fetch_all, "SELECT id, title, updated_UTC FROM conversations WHERE user_id = :u "
        "ORDER BY updated_UTC DESC, id DESC LIMIT 200", u=user["id"])
    return [{"id": r["id"], "title": r["title"], "updated_UTC": db.iso_utc(r["updated_UTC"])}
            for r in rows]


@router.get("/api/conversations/{conv_id}/messages")
async def conversation_messages(conv_id: int, user=Depends(auth.current_user)):
    if not await run_in_threadpool(_own_conversation, conv_id, user["id"]):
        return JSONResponse({"error": "not found"}, status_code=404)
    rows = await run_in_threadpool(
        db.fetch_all, "SELECT id, role, content, sources, created_UTC FROM messages "
        "WHERE conversation_id = :c ORDER BY id", c=conv_id)
    return [{"id": r["id"], "role": r["role"], "content": r["content"],
             "sources": json.loads(r["sources"]) if r["sources"] else [],
             "created_UTC": db.iso_utc(r["created_UTC"])} for r in rows]


@router.delete("/api/conversations/{conv_id}")
async def delete_conversation(conv_id: int, user=Depends(auth.csrf_user)):
    await run_in_threadpool(db.execute, "DELETE FROM conversations WHERE id = :c AND user_id = :u",
                            c=conv_id, u=user["id"])
    return {"ok": True}


def _prepare(user: dict, body: ChatIn) -> tuple[int, int, list[dict[str, str]]]:
    """Create/validate the conversation, load recent history and store the user's message.
    Returns (conversation id, user message id, history)."""
    now = db.utcnow()
    if body.conversation_id:
        if not _own_conversation(body.conversation_id, user["id"]):
            raise auth.Forbidden("Conversation not found.")
        conv_id = body.conversation_id
    else:
        title = " ".join(body.message.split())[:80] or "New conversation"
        conv_id = db.execute("INSERT INTO conversations (user_id, title, created_UTC, updated_UTC) "
                             "VALUES (:u, :t, :n, :n)", u=user["id"], t=title, n=now)
    history = db.fetch_all("SELECT role, content FROM (SELECT id, role, content FROM messages "
                           "WHERE conversation_id = :c ORDER BY id DESC LIMIT 6) t ORDER BY id",
                           c=conv_id)
    umid = db.execute("INSERT INTO messages (conversation_id, role, content, created_UTC) "
                      "VALUES (:c, 'user', :m, :n)", c=conv_id, m=body.message, n=now)
    return conv_id, umid, history


def _discard_question(conv_id: int, message_id: int) -> None:
    """Remove a stored user message that will get no answer (keeps history as Q/A pairs)."""
    db.execute("DELETE FROM messages WHERE id = :m AND conversation_id = :c AND role = 'user'",
               m=message_id, c=conv_id)


def _save_answer(conv_id: int, content: str, sources: list[dict]) -> int:
    now = db.utcnow()
    mid = db.execute("INSERT INTO messages (conversation_id, role, content, sources, created_UTC) "
                     "VALUES (:c, 'assistant', :m, :s, :n)",
                     c=conv_id, m=content, s=json.dumps(sources, ensure_ascii=False), n=now)
    db.execute("UPDATE conversations SET updated_UTC = :n WHERE id = :c", n=now, c=conv_id)
    return mid


INTERRUPTED = "*(answer interrupted)*"
NO_ANSWER = "*(no answer: an error occurred)*"
GENERIC_ERROR = "The answer could not be generated. Please try again."


def _interrupted(answer: str) -> str:
    return f"{answer}\n\n{INTERRUPTED}" if answer else INTERRUPTED


async def _save_shielded(conv_id: int, content: str, sources: list[dict]) -> int | None:
    """Save an assistant message even while the surrounding task is being cancelled.
    Returns the message id, or None if saving failed (logged)."""
    try:
        with anyio.CancelScope(shield=True):
            return await run_in_threadpool(_save_answer, conv_id, content, sources)
    except Exception:  # noqa: BLE001
        log.exception("could not save the assistant message (conversation %s)", conv_id)
        return None


@router.post("/api/chat")
async def chat(body: ChatIn, user=Depends(auth.csrf_user)):
    cfg = await run_in_threadpool(runtime.load)
    if cfg.embed_switching:  # nothing is stored for a question that cannot be answered now
        return JSONResponse({"error": str(runtime.EmbedSwitchInProgress())}, status_code=503)
    conv_id, user_mid, history = await run_in_threadpool(_prepare, user, body)
    coll_ids = await run_in_threadpool(retrieve.allowed_collection_ids, user)

    async def stream():
        answer, sources, saved = "", [], False
        try:
            yield _sse("conversation", {"id": conv_id})
            if history:
                yield _sse("status", {"text": "Understanding the question…"})
            query = await pipeline.condense(cfg, history, body.message)
            yield _sse("status", {"text": "Searching the documents…"})
            cands = await pipeline.candidates(cfg, query, coll_ids)
            if cfg.rerank_enabled and cands:
                yield _sse("status", {"text": "Ranking passages…"})
            chunks = await pipeline.rank(cfg, query, cands)
            # Only the passages that fit the context budget are sent, numbered and listed.
            msgs, chunks = prompt.build_prompt(body.message, chunks, history,
                                               cfg.extra_instructions, cfg.num_ctx)
            sources = prompt.sources_payload(chunks)
            yield _sse("sources", sources)
            if not chunks:
                answer = prompt.NOT_FOUND
                yield _sse("token", {"t": answer})
            else:
                yield _sse("status", {"text": "Writing the answer…"})
                async for piece in llm.chat_stream(cfg.llm_model, msgs, cfg.temperature,
                                                   cfg.num_ctx):
                    answer += piece
                    yield _sse("token", {"t": piece})
                sources = prompt.cited_sources(answer, sources)
                yield _sse("sources", sources)
            # Mark saved BEFORE awaiting, and shield the save: a disconnect arriving now cannot
            # make the cancel handler below insert a second copy.
            saved = True
            mid = await _save_shielded(conv_id, answer, sources)
            if mid is None:
                yield _sse("error", {"error": GENERIC_ERROR})
                return
            yield _sse("done", {"message_id": mid})
        except (asyncio.CancelledError, GeneratorExit):
            # The client went away: the disconnect cancels this task, or the generator is
            # closed at a yield. Keep what was written so the history stays user/assistant
            # pairs, then let the cancellation through.
            if not saved:
                saved = True
                await _save_shielded(conv_id, _interrupted(answer), sources)
            raise
        except runtime.EmbedSwitchInProgress as exc:
            # A switch started after the check above: no answer, so drop the stored question.
            if not saved:
                saved = True
                try:
                    with anyio.CancelScope(shield=True):
                        await run_in_threadpool(_discard_question, conv_id, user_mid)
                except Exception:  # noqa: BLE001
                    log.exception("could not remove the unanswered message (conversation %s)",
                                  conv_id)
            yield _sse("error", {"error": str(exc)})
        except Exception:  # noqa: BLE001
            log.exception("chat failed (conversation %s)", conv_id)
            if not saved:
                saved = True
                content = _interrupted(answer) if answer else NO_ANSWER
                await _save_shielded(conv_id, content, sources)
            yield _sse("error", {"error": GENERIC_ERROR})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
