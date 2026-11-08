# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Template rendering helpers shared by the route modules."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import quote

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from app.db import iso_utc

templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters["utc"] = iso_utc
templates.env.globals["year_range"] = "2026"


def render(request: Request, name: str, status_code: int = 200, **ctx: Any):
    user = getattr(request.state, "user", None)
    ctx.setdefault("msg", request.query_params.get("msg", ""))
    ctx.setdefault("err", request.query_params.get("err", ""))
    return templates.TemplateResponse(
        request, name, {"user": user, "csrf": user["csrf_token"] if user else "", **ctx},
        status_code=status_code,
    )


def redirect(url: str, msg: str = "", err: str = "") -> RedirectResponse:
    if msg or err:
        sep = "&" if "?" in url else "?"
        url += sep + ("msg=" + quote(msg) if msg else "err=" + quote(err))
    return RedirectResponse(url, status_code=303)


def human_size(n: int | None) -> str:
    size = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} GB"


templates.env.filters["size"] = human_size
