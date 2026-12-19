# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Password hashing, server-side sessions, CSRF and login rate limiting."""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from collections import deque
from datetime import timedelta
from functools import lru_cache
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Request
from starlette.concurrency import run_in_threadpool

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


@lru_cache(maxsize=1)
def dummy_hash() -> str:
    """A throwaway hash to verify against when the user doesn't exist (constant timing)."""
    return _hasher.hash(secrets.token_urlsafe(16))


async def ahash_password(password: str) -> str:
    """hash_password off the event loop (argon2 is deliberately slow)."""
    return await run_in_threadpool(hash_password, password)


async def averify_password(stored_hash: str, password: str) -> bool:
    """verify_password off the event loop."""
    return await run_in_threadpool(verify_password, stored_hash, password)


def validate_new_password(password: str) -> str | None:
    if len(password) < 10:
        return "Password must be at least 10 characters."
    if len(password) > 256:
        return "Password is too long."
    return None


# ---------------------------------------------------------------- sessions
def _token_id(token: str) -> str:
    key = get_settings().require_session_key().encode()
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
    """In-memory sliding window: at most `limit` attempts per `window` seconds per key.

    Keys whose window is empty are removed, and the number of tracked keys is capped at
    `max_keys` (oldest activity dropped first), so the table can't grow without bound.
    `prefix_limits` overrides `limit` for keys of the form "<prefix>:..." (e.g. {"user": 30}).
    """

    def __init__(self, limit: int = 10, window: float = 300.0, max_keys: int = 10000,
                 prefix_limits: dict[str, int] | None = None) -> None:
        self.limit, self.window, self.max_keys = limit, window, max_keys
        self.prefix_limits = dict(prefix_limits or {})
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def limit_for(self, key: str) -> int:
        return self.prefix_limits.get(key.split(":", 1)[0], self.limit)

    def _prune(self, key: str, now: float) -> deque[float] | None:
        """Drop expired timestamps of `key`; delete the key when nothing is left. Lock held."""
        q = self._hits.get(key)
        if q is None:
            return None
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            del self._hits[key]
            return None
        return q

    def _make_room(self, now: float) -> None:
        """Keep at most max_keys entries: sweep expired keys, then evict the stalest. Lock held."""
        if len(self._hits) < self.max_keys:
            return
        for k in list(self._hits):
            self._prune(k, now)
        if len(self._hits) >= self.max_keys * 9 // 10:
            # Evict in a batch (down to 80 %), so a flood of new keys doesn't re-sort every time.
            by_age = sorted(self._hits, key=lambda k: self._hits[k][-1])
            for k in by_age[: len(self._hits) - self.max_keys * 8 // 10]:
                del self._hits[k]

    def _record(self, key: str, now: float) -> None:
        q = self._prune(key, now)
        if q is None:
            self._make_room(now)
            q = self._hits[key] = deque()
        q.append(now)

    def hit(self, key: str) -> bool:
        """Record an attempt; return False (and don't record) if the key is over the limit."""
        now = time.monotonic()
        with self._lock:
            q = self._prune(key, now)
            if q is not None and len(q) >= self.limit_for(key):
                return False
            self._record(key, now)
            return True

    def blocked(self, *keys: str) -> bool:
        """True if any of the keys has used up its attempts (nothing is recorded)."""
        now = time.monotonic()
        with self._lock:
            for key in keys:
                q = self._prune(key, now)
                if q is not None and len(q) >= self.limit_for(key):
                    return True
            return False

    def reserve(self, *keys: str) -> tuple[float, tuple[str, ...]] | None:
        """Atomically check and record one attempt against every key, BEFORE the (slow)
        password check, so concurrent requests can't all slip past `blocked()`. Returns a
        reservation to hand to refund() on success, or None (nothing recorded) if any key is
        over its limit."""
        now = time.monotonic()
        with self._lock:
            for key in keys:
                q = self._prune(key, now)
                if q is not None and len(q) >= self.limit_for(key):
                    return None
            for key in keys:
                self._record(key, now)
        return now, keys

    def refund(self, reservation: tuple[float, tuple[str, ...]] | None) -> None:
        """Take back the attempt recorded by reserve() (the attempt succeeded)."""
        if not reservation:
            return
        stamp, keys = reservation
        with self._lock:
            for key in keys:
                q = self._hits.get(key)
                if q is None:
                    continue
                try:
                    q.remove(stamp)
                except ValueError:
                    pass
                if not q:
                    del self._hits[key]

    def fail(self, *keys: str) -> None:
        """Record one failed attempt against each key."""
        now = time.monotonic()
        with self._lock:
            for key in keys:
                self._record(key, now)

    def reset(self, key: str) -> None:
        with self._lock:
            self._hits.pop(key, None)

    def __len__(self) -> int:
        with self._lock:
            return len(self._hits)


# Failed logins are limited per client IP and, independently, per username, so neither
# rotating usernames from one address nor spreading guesses across addresses helps. The username
# limit is higher (30 vs 10 per 5 min) so one noisy client can't trivially lock out e.g. admin.
LOGIN_IP_LIMIT, LOGIN_USER_LIMIT, LOGIN_WINDOW_S = 10, 30, 300.0
login_limiter = RateLimiter(limit=LOGIN_IP_LIMIT, window=LOGIN_WINDOW_S,
                            prefix_limits={"user": LOGIN_USER_LIMIT})


def login_keys(ip: str, username: str) -> tuple[str, str]:
    return f"ip:{ip}", f"user:{username.strip().lower()}"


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
