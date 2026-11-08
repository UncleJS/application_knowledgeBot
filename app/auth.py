# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Password hashing, server-side sessions, CSRF and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import timedelta
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Request

from app import db
from app.config import get_settings

COOKIE_NAME = "kbot_session"
_hasher = PasswordHasher()


class LoginRequired(Exception):
    """Raised when a request has no valid session."""


class Forbidden(Exception):
    """Raised when the user lacks the needed role or the CSRF token is wrong."""


# ---------------------------------------------------------------- passwords
def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(stored_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(stored_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        return False


def validate_new_password(password: str) -> str | None:
    if len(password) < 10:
        return "Password must be at least 10 characters."
    if len(password) > 256:
        return "Password is too long."
    return None


# ---------------------------------------------------------------- sessions
def _token_id(token: str) -> str:
    key = get_settings().session_key.encode()
    return hmac.new(key, token.encode(), hashlib.sha256).hexdigest()


def create_session(user_id: int) -> str:
    """Create a session row and return the raw cookie token (only its HMAC is stored)."""
    token = secrets.token_urlsafe(32)
    now = db.utcnow()
    db.execute(
        "INSERT INTO sessions (id, user_id, csrf_token, created_UTC, expires_UTC) "
        "VALUES (:id, :uid, :csrf, :now, :exp)",
        id=_token_id(token), uid=user_id, csrf=secrets.token_hex(32), now=now,
        exp=now + timedelta(hours=get_settings().session_hours),
    )
    db.execute("UPDATE users SET last_login_UTC = :now WHERE id = :uid", now=now, uid=user_id)
    db.execute("DELETE FROM sessions WHERE expires_UTC < :now", now=now)
    return token


def delete_session(token: str | None) -> None:
    if token:
        db.execute("DELETE FROM sessions WHERE id = :id", id=_token_id(token))


def session_user(token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    return db.fetch_one(
        "SELECT u.id, u.username, u.role, s.csrf_token "
        "FROM sessions s JOIN users u ON u.id = s.user_id "
        "WHERE s.id = :id AND s.expires_UTC > :now AND u.is_active = 1",
        id=_token_id(token), now=db.utcnow(),
    )


# ---------------------------------------------------------------- dependencies
def optional_user(request: Request) -> dict[str, Any] | None:
    user = session_user(request.cookies.get(COOKIE_NAME))
    request.state.user = user
    return user


def current_user(request: Request) -> dict[str, Any]:
    user = optional_user(request)
    if not user:
        raise LoginRequired()
    return user


def require_admin(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if user["role"] != "admin":
        raise Forbidden("Admin access required.")
    return user


async def check_csrf(request: Request, user: dict[str, Any]) -> None:
    """Accept the token from the X-CSRF-Token header or a csrf_token form field."""
    sent = request.headers.get("x-csrf-token")
    if not sent:
        ctype = request.headers.get("content-type", "")
        if "form" in ctype:
            sent = (await request.form()).get("csrf_token")
    if not sent or not hmac.compare_digest(str(sent), user["csrf_token"]):
        raise Forbidden("Invalid or missing CSRF token. Reload the page and try again.")


async def csrf_user(request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    await check_csrf(request, user)
    return user


async def csrf_admin(request: Request, user: dict[str, Any] = Depends(require_admin)) -> dict[str, Any]:
    await check_csrf(request, user)
    return user


# ---------------------------------------------------------------- rate limit
class RateLimiter:
    """Simple in-memory sliding window: at most `limit` attempts per `window` seconds per key."""

    def __init__(self, limit: int = 10, window: float = 300.0) -> None:
        self.limit, self.window = limit, window
        self._hits: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def hit(self, key: str) -> bool:
        """Record an attempt; return False if the key is over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._hits[key]
            while q and now - q[0] > self.window:
                q.popleft()
            if len(q) >= self.limit:
                return False
            q.append(now)
            return True

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)


login_limiter = RateLimiter()


# ---------------------------------------------------------------- bootstrap
def ensure_admin() -> None:
    """Create the first admin from the kbot-admin-password secret if there are no users."""
    if db.fetch_one("SELECT id FROM users LIMIT 1"):
        return
    s = get_settings()
    if not s.admin_password:
        raise RuntimeError("No users exist and KBOT_ADMIN_PASSWORD(_FILE) is not set.")
    db.execute(
        "INSERT INTO users (username, password_hash, role, created_UTC) "
        "VALUES (:u, :h, 'admin', :now)",
        u=s.admin_username, h=hash_password(s.admin_password), now=db.utcnow(),
    )
