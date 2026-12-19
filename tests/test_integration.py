# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Integration tests against the running pod (run via `scripts/test.sh --integration`)."""

import os

import httpx
import pytest

BASE = os.environ.get("KBOT_TEST_URL", "http://127.0.0.1:10010")
pytestmark = pytest.mark.integration


def test_healthz():
    r = httpx.get(f"{BASE}/healthz", timeout=10)
    assert r.status_code == 200, r.text
    # Anonymous callers only learn whether the app is healthy (details are admin-only).
    assert r.json() == {"ok": True}
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff"


def test_oversized_anonymous_post_rejected():
    r = httpx.post(f"{BASE}/login", content=b"x" * (65 * 1024),
                   headers={"Content-Type": "application/x-www-form-urlencoded"}, timeout=10)
    assert r.status_code == 413


def test_login_page_and_redirect():
    r = httpx.get(f"{BASE}/", follow_redirects=False, timeout=10)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    r = httpx.get(f"{BASE}/login", timeout=10)
    assert r.status_code == 200 and 'data-theme="dark"' in r.text and "AGPL-3.0-or-later" in r.text


def test_api_requires_login():
    r = httpx.get(f"{BASE}/api/conversations", timeout=10)
    assert r.status_code == 401


def test_bad_login_rejected():
    r = httpx.post(f"{BASE}/login", data={"username": "nobody", "password": "nope"}, timeout=10)
    assert r.status_code in (401, 429)


@pytest.mark.skipif(not os.environ.get("KBOT_TEST_ADMIN_PASSWORD"), reason="admin password not given")
def test_admin_flow_and_chat():
    with httpx.Client(base_url=BASE, timeout=600) as c:
        r = c.post("/login", data={"username": "admin",
                                   "password": os.environ["KBOT_TEST_ADMIN_PASSWORD"]})
        assert r.status_code == 303
        page = c.get("/documents")
        assert page.status_code == 200
        csrf = page.text.split('data-csrf="', 1)[1].split('"', 1)[0]
        assert c.get("/api/conversations").status_code == 200
        r = c.post("/api/chat", json={"message": "What documents are available?"},
                   headers={"X-CSRF-Token": csrf})
        assert r.status_code == 200
        assert "event: done" in r.text or "event: error" in r.text
