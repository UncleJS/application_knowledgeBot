# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Login, logout and own-account (password change) pages."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.config import get_settings
from app.web import redirect, render

router = APIRouter()


@router.get("/login")
async def login_page(request: Request):
    if await run_in_threadpool(auth.optional_user, request):
        return redirect("/")
    return render(request, "login.html")


@router.post("/login")
async def login(request: Request, username: str = Form(...), password: str = Form(...)):
    ip = request.client.host if request.client else "unknown"
    if not auth.login_limiter.hit(ip):
        return render(request, "login.html", status_code=429,
                      err="Too many login attempts. Wait a few minutes and try again.")
    row = await run_in_threadpool(
        db.fetch_one, "SELECT id, password_hash, is_active FROM users WHERE username = :u",
        u=username.strip())
    ok = bool(row and row["is_active"]) and await run_in_threadpool(
        auth.verify_password, row["password_hash"], password)
    if not ok:
        return render(request, "login.html", status_code=401, err="Wrong username or password.",
                      username=username)
    auth.login_limiter.reset(ip)
    token = await run_in_threadpool(auth.create_session, row["id"])
    resp = redirect("/")
    s = get_settings()
    resp.set_cookie(auth.COOKIE_NAME, token, httponly=True, samesite="lax", secure=s.cookie_secure,
                    max_age=s.session_hours * 3600, path="/")
    return resp


@router.post("/logout")
async def logout(request: Request, _user=Depends(auth.csrf_user)):
    await run_in_threadpool(auth.delete_session, request.cookies.get(auth.COOKIE_NAME))
    resp = redirect("/login")
    resp.delete_cookie(auth.COOKIE_NAME, path="/")
    return resp


@router.get("/account")
async def account_page(request: Request, _user=Depends(auth.current_user)):
    return render(request, "account.html")


@router.post("/account/password")
async def change_password(current: str = Form(...), new: str = Form(...), confirm: str = Form(...),
                          user=Depends(auth.csrf_user)):
    row = await run_in_threadpool(db.fetch_one, "SELECT password_hash FROM users WHERE id = :id",
                                  id=user["id"])
    if not row or not auth.verify_password(row["password_hash"], current):
        return redirect("/account", err="Current password is wrong.")
    if new != confirm:
        return redirect("/account", err="New passwords don't match.")
    if problem := auth.validate_new_password(new):
        return redirect("/account", err=problem)
    await run_in_threadpool(db.execute, "UPDATE users SET password_hash = :h WHERE id = :id",
                            h=auth.hash_password(new), id=user["id"])
    # Sign out every other session of this user.
    await run_in_threadpool(db.execute, "DELETE FROM sessions WHERE user_id = :id AND csrf_token <> :c",
                            id=user["id"], c=user["csrf_token"])
    return redirect("/account", msg="Password changed.")
