# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Pure ASGI middleware: request body size limit and security headers.

Pure ASGI (not BaseHTTPMiddleware) so streamed responses (SSE chat answers) pass through
unbuffered and client disconnects still cancel the handler.
"""

from __future__ import annotations

import base64
import hashlib
import re
from pathlib import Path
from typing import Callable

from starlette.exceptions import HTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

TEMPLATES_DIR = Path(__file__).parent / "templates"
UPLOAD_PATH = "/documents/upload"
MAX_FILES_PER_UPLOAD = 20
DEFAULT_BODY_LIMIT = 64 * 1024
_INLINE_SCRIPT_RE = re.compile(r"<script>(.*?)</script>", re.S)


def inline_script_hashes(templates_dir: Path = TEMPLATES_DIR) -> list[str]:
    """CSP source expressions ('sha256-…') for every inline <script> in the templates.

    The scripts contain no template tags, so the rendered text equals the template text and
    the hash stays valid (e.g. the no-flash theme script in base.html).
    """
    hashes: set[str] = set()
    for tpl in sorted(templates_dir.glob("*.html")):
        for body in _INLINE_SCRIPT_RE.findall(tpl.read_text(encoding="utf-8")):
            if "{{" in body or "{%" in body:
                continue  # dynamic; a static hash can't cover it
            digest = hashlib.sha256(body.encode("utf-8")).digest()
            hashes.add(f"'sha256-{base64.b64encode(digest).decode()}'")
    return sorted(hashes)


def build_csp(script_hashes: list[str] | None = None) -> str:
    hashes = inline_script_hashes() if script_hashes is None else script_hashes
    script_src = " ".join(["'self'", *hashes])
    return ("default-src 'self'; "
            f"script-src {script_src}; "
            "img-src 'self' data:; "
            "object-src 'none'; frame-ancestors 'self'; base-uri 'self'; form-action 'self'")


def upload_body_limit(max_upload_mb: int) -> int:
    """Whole multipart body cap for the upload form: MAX_FILES_PER_UPLOAD files + 1 MB overhead."""
    return max_upload_mb * 1024 * 1024 * MAX_FILES_PER_UPLOAD + 1024 * 1024


class BodyTooLarge(HTTPException):
    """Raised from receive() once the streamed body passes the limit.

    An HTTPException, so FastAPI's body parsing re-raises it as-is (instead of turning it into
    a 400) and the exception middleware answers 413.
    """

    def __init__(self) -> None:
        super().__init__(status_code=413, detail="Request body too large.")


class BodySizeLimitMiddleware:
    """Reject requests whose body exceeds a per-route limit with 413.

    Checks Content-Length up front and also counts the bytes actually received, which covers
    chunked uploads and lying Content-Length headers.
    """

    def __init__(self, app: ASGIApp, limit_for: Callable[[Scope], int]) -> None:
        self.app = app
        self.limit_for = limit_for

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        limit = self.limit_for(scope)
        for name, value in scope.get("headers", []):
            if name == b"content-length":
                try:
                    too_big = int(value) > limit
                except ValueError:
                    too_big = True
                if too_big:
                    await _send_413(send)
                    return
                break

        received = 0
        started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    raise BodyTooLarge()
            return message

        async def tracking_send(message: Message) -> None:
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, tracking_send)
        except BodyTooLarge:
            if started:
                raise
            await _send_413(send)


async def _send_413(send: Send) -> None:
    body = b'{"error":"request body too large"}'
    await send({"type": "http.response.start", "status": 413,
                "headers": [(b"content-type", b"application/json"),
                            (b"content-length", str(len(body)).encode()),
                            (b"connection", b"close")]})
    await send({"type": "http.response.body", "body": body})


class SecurityHeadersMiddleware:
    """Add CSP and other security headers to every HTTP response (unless already set)."""

    def __init__(self, app: ASGIApp, csp: str | None = None) -> None:
        self.app = app
        csp = build_csp() if csp is None else csp
        self.headers: list[tuple[bytes, bytes]] = [
            (b"content-security-policy", csp.encode()),
            (b"x-content-type-options", b"nosniff"),
            (b"x-frame-options", b"SAMEORIGIN"),
            (b"referrer-policy", b"same-origin"),
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                present = {k.lower() for k, _ in headers}
                headers += [(k, v) for k, v in self.headers if k not in present]
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, receive, send_with_headers)


def default_limit_for(max_upload_mb: Callable[[], int]) -> Callable[[Scope], int]:
    """Body limit per request: the upload route gets the big cap, everything else 64 KB."""
    def limit_for(scope: Scope) -> int:
        if scope.get("method") == "POST" and scope.get("path") == UPLOAD_PATH:
            return upload_body_limit(max_upload_mb())
        return DEFAULT_BODY_LIMIT
    return limit_for
