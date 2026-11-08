# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""User management and application settings (admin only)."""

from __future__ import annotations

import re

from fastapi import APIRouter, Depends, Form, Request
from sqlalchemy import text
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.config import get_settings
from app.rag import llm
from app.web import redirect, render

router = APIRouter()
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
    await run_in_threadpool(
        db.execute, "INSERT INTO users (username, password_hash, role, created_UTC) "
        "VALUES (:u, :h, :r, :n)", u=username, h=auth.hash_password(password),
        r="admin" if role == "admin" else "user", n=db.utcnow())
    return redirect("/users", msg=f"User '{username}' created.")


def _admin_count(exclude: int) -> int:
    row = db.fetch_one("SELECT COUNT(*) AS n FROM users WHERE role = 'admin' AND is_active = 1 "
                       "AND id <> :id", id=exclude)
    return row["n"] if row else 0


@router.post("/users/{user_id}/update")
async def update_user(user_id: int, role: str = Form("user"), is_active: str = Form(""),
                      new_password: str = Form(""), admin=Depends(auth.csrf_admin)):
    role = "admin" if role == "admin" else "user"
    active = 1 if is_active else 0
    if (role != "admin" or not active) and await run_in_threadpool(_admin_count, user_id) == 0:
        return redirect("/users", err="At least one active admin must remain.")
    await run_in_threadpool(db.execute, "UPDATE users SET role = :r, is_active = :a WHERE id = :id",
                            r=role, a=active, id=user_id)
    if new_password:
        if problem := auth.validate_new_password(new_password):
            return redirect("/users", err=problem)
        await run_in_threadpool(db.execute, "UPDATE users SET password_hash = :h WHERE id = :id",
                                h=auth.hash_password(new_password), id=user_id)
    if new_password or not active:
        await run_in_threadpool(db.execute, "DELETE FROM sessions WHERE user_id = :id AND user_id <> :me",
                                id=user_id, me=admin["id"])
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
    await run_in_threadpool(go)
    return redirect("/users", msg="Collection access updated.")


@router.post("/users/{user_id}/delete")
async def delete_user(user_id: int, admin=Depends(auth.csrf_admin)):
    if user_id == admin["id"]:
        return redirect("/users", err="You can't delete your own account.")
    if await run_in_threadpool(_admin_count, user_id) == 0:
        return redirect("/users", err="At least one active admin must remain.")
    await run_in_threadpool(db.execute, "DELETE FROM users WHERE id = :id", id=user_id)
    return redirect("/users", msg="User deleted.")


# ---------------------------------------------------------------- settings
@router.get("/settings")
async def settings_page(request: Request, _admin=Depends(auth.require_admin)):
    s = get_settings()
    try:
        models = (await llm.health())["models"]
    except Exception:  # noqa: BLE001
        models = []
    values = {
        "llm_model": await run_in_threadpool(db.get_setting, "llm_model", s.llm_model),
        "top_k": await run_in_threadpool(db.get_setting, "top_k", "6"),
        "temperature": await run_in_threadpool(db.get_setting, "temperature", "0.2"),
        "extra_instructions": await run_in_threadpool(db.get_setting, "extra_instructions", ""),
    }
    return render(request, "settings.html", values=values, models=models, embed_model=s.embed_model)


@router.post("/settings")
async def save_settings(llm_model: str = Form(...), top_k: int = Form(6), temperature: float = Form(0.2),
                        extra_instructions: str = Form(""), _admin=Depends(auth.csrf_admin)):
    top_k = max(1, min(top_k, 20))
    temperature = max(0.0, min(temperature, 1.5))
    for k, v in (("llm_model", llm_model.strip()[:128]), ("top_k", str(top_k)),
                 ("temperature", f"{temperature:.2f}"), ("extra_instructions", extra_instructions[:4000])):
        await run_in_threadpool(db.set_setting, k, v)
    return redirect("/settings", msg="Settings saved.")
