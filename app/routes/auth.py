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
    # request.client is the socket peer, or the X-Forwarded-For client only when the peer is
    # listed in KBOT_TRUSTED_PROXIES (see app/serve.py), so it can't be spoofed by a client.
    ip = request.client.host if request.client else "unknown"
    keys = auth.login_keys(ip, username)
    # Count the attempt up front (refunded on success): concurrent guesses can't all pass a
    # check-then-record window while argon2 runs.
    reservation = auth.login_limiter.reserve(*keys)
    if reservation is None:
        return render(request, "login.html", status_code=429,
                      err="Too many login attempts. Wait a few minutes and try again.")
    try:
        row = await run_in_threadpool(
            db.fetch_one, "SELECT id, password_hash, is_active FROM users WHERE username = :u",
            u=username.strip())
        if row and row["is_active"]:
            ok = await auth.averify_password(row["password_hash"], password)
        else:  # same argon2 cost, so response time doesn't reveal whether the user exists
            await auth.averify_password(auth.dummy_hash(), password)
            ok = False
    except Exception:
        auth.login_limiter.refund(reservation)  # a server error is not a failed guess
        raise
    if not ok:  # the reserved attempt stays recorded as the failure
        return render(request, "login.html", status_code=401, err="Wrong username or password.",
                      username=username)
    auth.login_limiter.refund(reservation)
    auth.login_limiter.reset(keys[1])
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
    key = f"account:{user['id']}"
    reservation = auth.login_limiter.reserve(key)
    if reservation is None:
        return redirect("/account", err="Too many wrong attempts. Wait a few minutes and try again.")
    try:
        row = await run_in_threadpool(db.fetch_one, "SELECT password_hash FROM users WHERE id = :id",
                                      id=user["id"])
        ok = bool(row) and await auth.averify_password(row["password_hash"], current)
    except Exception:
        auth.login_limiter.refund(reservation)  # a server error is not a failed guess
        raise
    if not ok:
        return redirect("/account", err="Current password is wrong.")  # reservation = the failure
    auth.login_limiter.reset(key)
    if new != confirm:
        return redirect("/account", err="New passwords don't match.")
    if problem := auth.validate_new_password(new):
        return redirect("/account", err=problem)
    new_hash = await auth.ahash_password(new)
    await run_in_threadpool(db.execute, "UPDATE users SET password_hash = :h WHERE id = :id",
                            h=new_hash, id=user["id"])
    # Sign out every other session of this user.
    await run_in_threadpool(db.execute, "DELETE FROM sessions WHERE user_id = :id AND csrf_token <> :c",
                            id=user["id"], c=user["csrf_token"])
    return redirect("/account", msg="Password changed.")
