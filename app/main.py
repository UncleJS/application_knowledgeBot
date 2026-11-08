# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""FastAPI application entry point."""

from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app import auth, db
from app.rag import llm
from app.routes import admin, auth as auth_routes, chat, documents
from app.web import redirect, render

logging.basicConfig(level=logging.INFO, format="%(asctime)sZ %(levelname)s %(name)s: %(message)s")
logging.Formatter.converter = time.gmtime
log = logging.getLogger("kbot.app")
ROOT = Path(__file__).resolve().parent.parent


def _startup() -> None:
    db.wait_for_db()
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "migrations"))
    command.upgrade(cfg, "head")
    auth.ensure_admin()
    log.info("startup complete")


@asynccontextmanager
async def lifespan(_: FastAPI):
    await run_in_threadpool(_startup)
    yield


app = FastAPI(title="Knowledge Bot", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(auth_routes.router)
app.include_router(chat.router)
app.include_router(documents.router)
app.include_router(admin.router)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    response.headers.setdefault("Referrer-Policy", "same-origin")
    return response


def _wants_json(request: Request) -> bool:
    return request.url.path.startswith("/api/") or "application/json" in request.headers.get("accept", "")


@app.exception_handler(auth.LoginRequired)
async def _login_required(request: Request, _exc: auth.LoginRequired):
    if _wants_json(request):
        return JSONResponse({"error": "login required"}, status_code=401)
    return redirect("/login")


@app.exception_handler(auth.Forbidden)
async def _forbidden(request: Request, exc: auth.Forbidden):
    if _wants_json(request):
        return JSONResponse({"error": str(exc)}, status_code=403)
    return render(request, "error.html", status_code=403, title="Forbidden", detail=str(exc))


@app.get("/healthz")
async def healthz():
    out: dict = {"status": "ok"}
    try:
        await run_in_threadpool(db.fetch_one, "SELECT 1 AS ok")
        out["db"] = "ok"
    except Exception as exc:  # noqa: BLE001
        out["db"], out["status"] = f"error: {exc.__class__.__name__}", "degraded"
    try:
        out["ollama"] = await llm.health()
    except Exception as exc:  # noqa: BLE001
        out["ollama"], out["status"] = f"error: {exc.__class__.__name__}", "degraded"
    return JSONResponse(out, status_code=200 if out["status"] == "ok" else 503)
