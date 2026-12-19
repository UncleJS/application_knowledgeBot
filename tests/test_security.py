# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Security unit tests: rate limiter, body size limit, headers, file serving, config.

No database or model server needed.
"""

from __future__ import annotations

import base64
import hashlib
import re

import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import PlainTextResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app import auth
from app.config import Settings
from app.middleware import (DEFAULT_BODY_LIMIT, MAX_FILES_PER_UPLOAD, TEMPLATES_DIR,
                            BodySizeLimitMiddleware, SecurityHeadersMiddleware, build_csp,
                            default_limit_for, inline_script_hashes, upload_body_limit)
from app.routes.documents import file_disposition, mime_for
from app.serve import proxy_options


# ---------------------------------------------------------------- rate limiter
class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch):
    c = FakeClock()
    monkeypatch.setattr(auth.time, "monotonic", c)
    return c


def test_login_keys_cover_ip_and_lowercased_username():
    assert auth.login_keys("10.0.0.1", "  Alice ") == ("ip:10.0.0.1", "user:alice")


def test_username_key_limits_independently_of_ip(clock):
    rl = auth.RateLimiter(limit=3, window=60)
    # One username attacked from many addresses: the username key trips.
    for i in range(3):
        keys = auth.login_keys(f"10.0.0.{i}", "admin")
        assert not rl.blocked(*keys)
        rl.fail(*keys)
    assert rl.blocked(*auth.login_keys("10.0.0.99", "ADMIN"))
    assert not rl.blocked(*auth.login_keys("10.0.0.99", "bob"))
    # Many usernames from one address: the IP key trips.
    for name in ("u1", "u2", "u3"):
        rl.fail(*auth.login_keys("192.0.2.7", name))
    assert rl.blocked(*auth.login_keys("192.0.2.7", "someone-new"))


def test_login_limiter_username_limit_is_softer_than_ip():
    rl = auth.login_limiter
    assert rl.limit_for("ip:10.0.0.1") == auth.LOGIN_IP_LIMIT == 10
    assert rl.limit_for("user:admin") == auth.LOGIN_USER_LIMIT == 30
    assert rl.limit_for("account:1") == auth.LOGIN_IP_LIMIT


def test_prefix_limits_apply_per_key(clock):
    rl = auth.RateLimiter(limit=2, window=60, prefix_limits={"user": 4})
    # Two addresses, one username: each IP key trips at 2, the username only at 4.
    for ip in ("10.0.0.1", "10.0.0.2"):
        for _ in range(2):
            assert rl.reserve(*auth.login_keys(ip, "admin")) is not None
        assert rl.blocked(f"ip:{ip}")
    assert rl.blocked("user:admin")
    assert rl.reserve(*auth.login_keys("10.0.0.3", "admin")) is None


def test_reserve_counts_before_the_check_and_refund_takes_it_back(clock):
    rl = auth.RateLimiter(limit=2, window=60)
    keys = auth.login_keys("10.0.0.1", "alice")
    r1 = rl.reserve(*keys)
    r2 = rl.reserve(*keys)                # concurrent attempts both counted up front
    assert r1 and r2
    assert rl.reserve(*keys) is None      # third concurrent attempt is refused...
    assert len(rl._hits["ip:10.0.0.1"]) == 2  # ...and records nothing
    rl.refund(r1)                         # first one succeeded
    assert not rl.blocked(*keys)
    clock.now += 1
    rl.refund(rl.reserve(*keys))          # refund removes only its own stamp
    assert len(rl._hits["ip:10.0.0.1"]) == 1
    rl.refund(r2)
    assert len(rl) == 0                   # emptied keys are removed
    rl.refund(None)                       # no-op


def test_reset_only_clears_one_key(clock):
    rl = auth.RateLimiter(limit=2, window=60)
    keys = auth.login_keys("10.0.0.1", "alice")
    rl.fail(*keys)
    rl.fail(*keys)
    rl.reset(keys[1])
    assert rl.blocked(*keys)          # IP key still full
    assert not rl.blocked(keys[1])


def test_expired_keys_are_pruned(clock):
    rl = auth.RateLimiter(limit=2, window=60)
    rl.fail("ip:a", "user:a")
    assert len(rl) == 2
    clock.now += 61
    assert not rl.blocked("ip:a", "user:a")
    assert len(rl) == 0               # empty windows are removed, not kept as empty deques
    assert rl.hit("k")
    clock.now += 61
    assert rl.hit("k") and len(rl) == 1


def test_key_table_is_capped(clock):
    rl = auth.RateLimiter(limit=5, window=60, max_keys=100)
    for i in range(1000):
        clock.now += 0.001
        rl.fail(f"ip:{i}")
    assert len(rl) <= 100
    assert rl._hits.get("ip:999")      # the newest keys survive


def test_hit_keeps_old_semantics(clock):
    rl = auth.RateLimiter(limit=3, window=60)
    assert all(rl.hit("ip") for _ in range(3))
    assert not rl.hit("ip")
    rl.reset("ip")
    assert rl.hit("ip")


# ---------------------------------------------------------------- body size limit
async def _echo(request: Request):
    body = await request.body()
    return PlainTextResponse(f"got {len(body)}")


async def _sse(_request: Request):
    async def gen():
        for i in range(3):
            yield f"event: token\ndata: {i}\n\n"
    return StreamingResponse(gen(), media_type="text/event-stream")


async def _own_csp(_request: Request):
    return PlainTextResponse("x", headers={"Content-Security-Policy": "sandbox"})


def _client(limit: int = 100) -> TestClient:
    inner = Starlette(routes=[Route("/echo", _echo, methods=["POST"]),
                              Route("/sse", _sse), Route("/own", _own_csp)])
    app = SecurityHeadersMiddleware(BodySizeLimitMiddleware(inner, limit_for=lambda _s: limit),
                                    csp="default-src 'self'")
    return TestClient(app)


def test_small_body_passes():
    r = _client().post("/echo", content=b"x" * 50)
    assert r.status_code == 200 and r.text == "got 50"


def test_big_content_length_rejected():
    r = _client().post("/echo", content=b"x" * 101)
    assert r.status_code == 413


def test_streamed_overflow_rejected():
    def chunks():  # no Content-Length: sent chunked, so only the byte count can catch it
        for _ in range(10):
            yield b"x" * 30
    r = _client().post("/echo", content=chunks())
    assert r.status_code == 413


def test_sse_streams_with_security_headers():
    r = _client().get("/sse")
    assert r.status_code == 200
    assert r.text.count("event: token") == 3
    assert r.headers["content-security-policy"] == "default-src 'self'"
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "same-origin"


def test_route_csp_is_not_overridden():
    r = _client().get("/own")
    assert r.headers["content-security-policy"] == "sandbox"
    assert r.headers["x-content-type-options"] == "nosniff"


def test_limits_per_route():
    limit_for = default_limit_for(lambda: 100)
    assert limit_for({"method": "POST", "path": "/documents/upload"}) == upload_body_limit(100)
    assert upload_body_limit(100) == 100 * 1024 * 1024 * MAX_FILES_PER_UPLOAD + 1024 * 1024
    assert limit_for({"method": "POST", "path": "/login"}) == DEFAULT_BODY_LIMIT
    assert limit_for({"method": "GET", "path": "/documents/upload"}) == DEFAULT_BODY_LIMIT


# ---------------------------------------------------------------- CSP
def test_csp_allows_the_theme_script_by_hash():
    html = (TEMPLATES_DIR / "base.html").read_text(encoding="utf-8")
    script = re.search(r"<script>(.*?)</script>", html, re.S).group(1)
    expected = "'sha256-" + base64.b64encode(hashlib.sha256(script.encode()).digest()).decode() + "'"
    assert expected in inline_script_hashes()
    csp = build_csp()
    assert f"script-src 'self' {expected}" in csp
    for part in ("default-src 'self'", "img-src 'self' data:", "object-src 'none'",
                 "frame-ancestors 'self'", "base-uri 'self'", "form-action 'self'"):
        assert part in csp
    assert "unsafe-inline" not in csp


def test_templates_have_no_inline_handlers_or_styles():
    for tpl in TEMPLATES_DIR.glob("*.html"):
        text = tpl.read_text(encoding="utf-8")
        assert not re.search(r"\son[a-z]+\s*=", text), f"inline event handler in {tpl.name}"
        assert not re.search(r"\sstyle\s*=", text), f"inline style attribute in {tpl.name}"


# ---------------------------------------------------------------- file serving
def test_mime_comes_from_extension():
    assert mime_for("report.PDF") == "application/pdf"
    assert mime_for("x.png") == "image/png"
    assert mime_for("x.svg") == "application/octet-stream"   # not an accepted type
    assert mime_for("noext") == "application/octet-stream"


def test_inline_only_for_allowlist():
    mime, disp, csp = file_disposition("x.png")   # even if stored as image/svg+xml
    assert (mime, disp) == ("image/png", "inline") and csp.startswith("sandbox")
    assert file_disposition("x.svg")[1] == "attachment"
    assert file_disposition("page.html")[1] == "attachment"
    assert file_disposition("page.htm")[1] == "attachment"
    assert file_disposition("notes.md")[1] == "attachment"
    assert file_disposition("mail.eml")[1] == "attachment"
    assert file_disposition("a.txt")[:2] == ("text/plain", "inline")
    mime, disp, csp = file_disposition("doc.pdf")
    assert (mime, disp) == ("application/pdf", "inline")
    assert "sandbox" not in csp   # Chrome's PDF viewer won't render sandboxed documents
    for ext in ("jpg", "jpeg", "webp", "bmp", "tif", "tiff"):
        assert file_disposition(f"scan.{ext}")[1] == "inline"


# ---------------------------------------------------------------- config / serve
def test_session_key_fails_closed(monkeypatch):
    monkeypatch.delenv("KBOT_SESSION_KEY", raising=False)
    monkeypatch.delenv("KBOT_SESSION_KEY_FILE", raising=False)
    monkeypatch.delenv("KBOT_DEV", raising=False)
    with pytest.raises(RuntimeError, match="KBOT_SESSION_KEY"):
        Settings().require_session_key()
    monkeypatch.setenv("KBOT_SESSION_KEY", "")
    with pytest.raises(RuntimeError):
        Settings().require_session_key()


def test_session_key_dev_and_secret_file(monkeypatch, tmp_path):
    monkeypatch.delenv("KBOT_SESSION_KEY", raising=False)
    monkeypatch.delenv("KBOT_SESSION_KEY_FILE", raising=False)
    monkeypatch.setenv("KBOT_DEV", "1")
    assert Settings().require_session_key() == "dev-only-key"
    monkeypatch.delenv("KBOT_DEV")
    secret = tmp_path / "key"
    secret.write_text("s3cret-value\n")
    monkeypatch.setenv("KBOT_SESSION_KEY_FILE", str(secret))
    assert Settings().require_session_key() == "s3cret-value"


def test_trusted_proxies(monkeypatch):
    monkeypatch.delenv("KBOT_TRUSTED_PROXIES", raising=False)
    assert Settings().trusted_proxies == ()
    assert proxy_options(()) == {"proxy_headers": False}
    monkeypatch.setenv("KBOT_TRUSTED_PROXIES", " 10.0.0.1, 192.168.0.0/16 ,")
    s = Settings()
    assert s.trusted_proxies == ("10.0.0.1", "192.168.0.0/16")
    assert proxy_options(s.trusted_proxies) == {"proxy_headers": True,
                                                "forwarded_allow_ips": "10.0.0.1,192.168.0.0/16"}
