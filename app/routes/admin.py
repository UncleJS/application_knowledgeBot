# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""User management and application settings (admin only)."""

from __future__ import annotations

import logging
import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.rag import embed_switch, llm, runtime
from app.web import redirect, render

router = APIRouter()
log = logging.getLogger("kbot.admin")
USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")


def _users() -> list[dict]:
    users = db.fetch_all("SELECT id, username, role, is_active, created_UTC, last_login_UTC "
                         "FROM users ORDER BY username")
    access = db.fetch_all("SELECT user_id, collection_id FROM collection_access")
    for u in users:
        u["collections"] = {a["collection_id"] for a in access if a["user_id"] == u["id"]}
    return users


@router.get("/users")
async def users_page(request: Request, _admin=Depends(auth.require_admin)):
    return render(request, "users.html", users=await run_in_threadpool(_users),
                  collections=await run_in_threadpool(
                      db.fetch_all, "SELECT id, name, is_public FROM collections ORDER BY name"))


@router.post("/users")
async def create_user(username: str = Form(...), password: str = Form(...), role: str = Form("user"),
                      _admin=Depends(auth.csrf_admin)):
    username = username.strip()
    if not USERNAME_RE.match(username):
        return redirect("/users", err="Username: 3-64 characters, letters, digits, . _ - only.")
    if problem := auth.validate_new_password(password):
        return redirect("/users", err=problem)
    if await run_in_threadpool(db.fetch_one, "SELECT id FROM users WHERE username = :u", u=username):
        return redirect("/users", err=f"User '{username}' already exists.")
    pw_hash = await auth.ahash_password(password)
    try:
        await run_in_threadpool(
            db.execute, "INSERT INTO users (username, password_hash, role, created_UTC) "
            "VALUES (:u, :h, :r, :n)", u=username, h=pw_hash,
            r="admin" if role == "admin" else "user", n=db.utcnow())
    except IntegrityError:  # created concurrently
        return redirect("/users", err=f"User '{username}' already exists.")
    return redirect("/users", msg=f"User '{username}' created.")


def _lock_admins(conn, user_id: int) -> tuple[dict | None, int]:
    """Lock the target user and every active admin (one statement, id order, so concurrent
    admin edits serialize instead of deadlocking). Returns (target row, other active admins)."""
    rows = conn.execute(text(
        "SELECT id, role, is_active FROM users WHERE id = :id OR (role = 'admin' AND is_active = 1) "
        "ORDER BY id FOR UPDATE"), {"id": user_id}).mappings().all()
    target = next((dict(r) for r in rows if r["id"] == user_id), None)
    others = sum(1 for r in rows if r["id"] != user_id and r["role"] == "admin" and r["is_active"])
    return target, others


def _update_user_tx(user_id: int, role: str, active: int, pw_hash: str | None, me: int) -> str | None:
    """Apply a user update atomically; return an error message or None."""
    with db.engine().begin() as conn:
        target, other_admins = _lock_admins(conn, user_id)
        if not target:
            return "User not found."
        if (role != "admin" or not active) and other_admins == 0:
            return "At least one active admin must remain."
        conn.execute(text("UPDATE users SET role = :r, is_active = :a WHERE id = :id"),
                     {"r": role, "a": active, "id": user_id})
        if pw_hash:
            conn.execute(text("UPDATE users SET password_hash = :h WHERE id = :id"),
                         {"h": pw_hash, "id": user_id})
        if pw_hash or not active:
            conn.execute(text("DELETE FROM sessions WHERE user_id = :id AND user_id <> :me"),
                         {"id": user_id, "me": me})
    return None


@router.post("/users/{user_id}/update")
async def update_user(user_id: int, role: str = Form("user"), is_active: str = Form(""),
                      new_password: str = Form(""), admin=Depends(auth.csrf_admin)):
    role = "admin" if role == "admin" else "user"
    active = 1 if is_active else 0
    # Validate everything before writing anything.
    if new_password and (problem := auth.validate_new_password(new_password)):
        return redirect("/users", err=problem)
    pw_hash = await auth.ahash_password(new_password) if new_password else None
    if err := await run_in_threadpool(_update_user_tx, user_id, role, active, pw_hash, admin["id"]):
        return redirect("/users", err=err)
    return redirect("/users", msg="User updated.")


@router.post("/users/{user_id}/access")
async def update_access(request: Request, user_id: int, _admin=Depends(auth.csrf_admin)):
    form = await request.form()
    ids = {int(x) for x in form.getlist("collection_ids") if str(x).isdigit()}

    def go() -> None:
        with db.engine().begin() as conn:
            conn.execute(text("DELETE FROM collection_access WHERE user_id = :u"), {"u": user_id})
            if ids:
                conn.execute(text("INSERT INTO collection_access (user_id, collection_id) "
                                  "SELECT :u, id FROM collections WHERE id = :c"),
                             [{"u": user_id, "c": c} for c in ids])
    try:
        await run_in_threadpool(go)
    except IntegrityError:  # the user was deleted meanwhile
        return redirect("/users", err="User not found.")
    return redirect("/users", msg="Collection access updated.")


def _delete_user_tx(user_id: int) -> str | None:
    with db.engine().begin() as conn:
        target, other_admins = _lock_admins(conn, user_id)
        if not target:
            return "User not found."
        if other_admins == 0:
            return "At least one active admin must remain."
        conn.execute(text("DELETE FROM users WHERE id = :id"), {"id": user_id})
    return None


@router.post("/users/{user_id}/delete")
async def delete_user(user_id: int, admin=Depends(auth.csrf_admin)):
    if user_id == admin["id"]:
        return redirect("/users", err="You can't delete your own account.")
    if err := await run_in_threadpool(_delete_user_tx, user_id):
        return redirect("/users", err=err)
    return redirect("/users", msg="User deleted.")


# ---------------------------------------------------------------- settings
def _settings_context() -> dict:
    cfg = runtime.load()
    return {"cfg": cfg, "stats": embed_switch.index_stats()}


@router.get("/settings")
async def settings_page(request: Request, _admin=Depends(auth.require_admin)):
    try:
        models = (await llm.health())["models"]
        ollama_ok = True
    except Exception:  # noqa: BLE001
        models, ollama_ok = [], False
    ctx = await run_in_threadpool(_settings_context)
    cfg = ctx["cfg"]
    values = {
        "llm_model": cfg.llm_model,
        "top_k": cfg.top_k,
        "temperature": f"{cfg.temperature:.2f}",
        "extra_instructions": cfg.extra_instructions,
        "num_ctx": cfg.num_ctx,
        "rerank_enabled": cfg.rerank_enabled,
        "rerank_min_score": f"{cfg.rerank_min_score:.2f}",
    }
    return render(request, "settings.html", values=values, ollama_ok=ollama_ok,
                  answer_models=llm.answer_models(models),
                  embedding_models=llm.embedding_models(models),
                  embed_model=cfg.embed_model, embed_dim=cfg.embed_dim,
                  embed_switching=cfg.embed_switching, stats=ctx["stats"],
                  num_ctx_min=runtime.NUM_CTX_MIN, num_ctx_max=runtime.NUM_CTX_MAX)


@router.post("/settings")
async def save_settings(llm_model: str = Form(...), top_k: int = Form(6), temperature: float = Form(0.2),
                        extra_instructions: str = Form(""),
                        num_ctx: int = Form(runtime.DEFAULT_NUM_CTX),
                        rerank_enabled: str = Form(""),
                        rerank_min_score: float = Form(runtime.DEFAULT_RERANK_MIN_SCORE),
                        _admin=Depends(auth.csrf_admin)):
    llm_model = llm_model.strip()[:128]
    if not embed_switch.valid_model_name(llm_model):
        return redirect("/settings", err="Answer model: enter an Ollama model name.")
    if llm.is_embedding_model(llm_model):
        return redirect("/settings", err=f"{llm_model} is an embedding model; pick a chat model.")
    top_k = max(1, min(top_k, 20))
    temperature = max(0.0, min(temperature, 1.5))
    num_ctx = runtime.clamp_num_ctx(num_ctx)
    rerank_min_score = max(0.0, min(rerank_min_score, 1.0))
    for k, v in (("llm_model", llm_model), ("top_k", str(top_k)),
                 ("temperature", f"{temperature:.2f}"), ("extra_instructions", extra_instructions[:4000]),
                 ("num_ctx", str(num_ctx)), ("rerank_enabled", "1" if rerank_enabled else "0"),
                 ("rerank_min_score", f"{rerank_min_score:.3f}")):
        await run_in_threadpool(db.set_setting, k, v)
    return redirect("/settings", msg="Settings saved.")


@router.post("/settings/embedding")
async def switch_embedding_model(embed_model: str = Form(...), confirm_model: str = Form(""),
                                 _admin=Depends(auth.csrf_admin)):
    model = embed_model.strip()
    if not embed_switch.valid_model_name(model):
        return redirect("/settings", err="Embedding model: enter an Ollama model name.")
    if confirm_model.strip() != model:
        return redirect("/settings", err="Type the new model name again in the confirmation field.")
    try:
        dim = await llm.probe_embed_dim(model)
    except Exception as exc:  # noqa: BLE001
        return redirect("/settings", err=f"Could not embed with {model} (is it pulled in Ollama?): "
                                         f"{str(exc)[:200]}")
    if not 1 <= dim <= embed_switch.MAX_DIM:
        return redirect("/settings", err=f"{model} returns {dim}-dim vectors; MariaDB allows "
                                         f"1..{embed_switch.MAX_DIM}.")
    try:
        n = await run_in_threadpool(embed_switch.switch_embedding, model, dim)
    except embed_switch.SwitchError as exc:
        return redirect("/settings", err=str(exc))
    except Exception as exc:  # noqa: BLE001
        log.exception("embedding switch failed")
        return redirect("/settings", err=f"Switch failed and chat is paused; fix the cause and run "
                                         f"the switch again. {exc.__class__.__name__}: {str(exc)[:200]}")
    return redirect("/settings", msg=f"Embedding model is now {model} ({dim} dims). "
                                     f"{n} document(s) queued for re-indexing.")
