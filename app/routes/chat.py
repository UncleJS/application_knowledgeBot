# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Chat page, conversation API and the streaming (SSE) answer endpoint."""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.config import get_settings
from app.rag import llm, prompt, retrieve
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


def _prepare(user: dict, body: ChatIn) -> tuple[int, list[dict[str, str]]]:
    """Create/validate the conversation, load recent history and store the user's message."""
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
    db.execute("INSERT INTO messages (conversation_id, role, content, created_UTC) "
               "VALUES (:c, 'user', :m, :n)", c=conv_id, m=body.message, n=now)
    return conv_id, history


def _save_answer(conv_id: int, content: str, sources: list[dict]) -> int:
    now = db.utcnow()
    mid = db.execute("INSERT INTO messages (conversation_id, role, content, sources, created_UTC) "
                     "VALUES (:c, 'assistant', :m, :s, :n)",
                     c=conv_id, m=content, s=json.dumps(sources, ensure_ascii=False), n=now)
    db.execute("UPDATE conversations SET updated_UTC = :n WHERE id = :c", n=now, c=conv_id)
    return mid


@router.post("/api/chat")
async def chat(body: ChatIn, user=Depends(auth.csrf_user)):
    conv_id, history = await run_in_threadpool(_prepare, user, body)
    s = get_settings()
    model = await run_in_threadpool(db.get_setting, "llm_model", s.llm_model)
    top_k = int(await run_in_threadpool(db.get_setting, "top_k", "6"))
    temperature = float(await run_in_threadpool(db.get_setting, "temperature", "0.2"))
    extra = await run_in_threadpool(db.get_setting, "extra_instructions", "")
    coll_ids = await run_in_threadpool(retrieve.allowed_collection_ids, user)

    async def stream():
        answer, sources = "", []
        yield _sse("conversation", {"id": conv_id})
        try:
            query = body.message
            if history:
                yield _sse("status", {"text": "Understanding the question…"})
                condensed = await llm.chat_once(model, prompt.condense_messages(history, body.message))
                query = condensed.splitlines()[0].strip() if condensed.strip() else body.message
            yield _sse("status", {"text": "Searching the documents…"})
            vec = (await llm.aembed([query]))[0]
            chunks = await run_in_threadpool(retrieve.search, vec, query, coll_ids, top_k)
            sources = prompt.sources_payload(chunks)
            yield _sse("sources", sources)
            if not chunks:
                answer = prompt.NOT_FOUND
                yield _sse("token", {"t": answer})
            else:
                yield _sse("status", {"text": "Writing the answer…"})
                msgs = prompt.build_messages(body.message, chunks, history, extra)
                async for piece in llm.chat_stream(model, msgs, temperature):
                    answer += piece
                    yield _sse("token", {"t": piece})
                sources = prompt.cited_sources(answer, sources)
                yield _sse("sources", sources)
            mid = await run_in_threadpool(_save_answer, conv_id, answer, sources)
            yield _sse("done", {"message_id": mid})
        except Exception as exc:  # noqa: BLE001
            log.exception("chat failed")
            if answer:
                await run_in_threadpool(_save_answer, conv_id, answer + "\n\n*(answer interrupted)*",
                                        sources)
            yield _sse("error", {"error": f"{exc.__class__.__name__}: {exc}"[:500]})

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})
