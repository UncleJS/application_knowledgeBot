# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Database engine. Every connection runs with time_zone '+00:00' (all stored times are UTC)."""

from __future__ import annotations

import logging
import time
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

from app.config import get_settings

log = logging.getLogger(__name__)
_engine: Engine | None = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_engine(
            get_settings().db_url,
            pool_pre_ping=True,
            pool_recycle=1800,
            pool_size=10,
            max_overflow=10,
            connect_args={"init_command": "SET time_zone = '+00:00'"},
        )
    return _engine


def utcnow() -> datetime:
    """Naive UTC datetime for DATETIME columns (the DB session is UTC)."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def iso_utc(value: datetime | None) -> str | None:
    """DB value (naive UTC) -> ISO 8601 with Z, as the API and templates expect."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_all(sql: str, **params: Any) -> list[dict[str, Any]]:
    with engine().connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def fetch_one(sql: str, **params: Any) -> dict[str, Any] | None:
    with engine().connect() as conn:
        row = conn.execute(text(sql), params).first()
        return dict(row._mapping) if row else None


def execute(sql: str, **params: Any) -> int:
    """Run a write statement in its own transaction; returns lastrowid (or rowcount)."""
    with engine().begin() as conn:
        res = conn.execute(text(sql), params)
        return res.lastrowid or res.rowcount


def wait_for_db(timeout: float = 180.0) -> None:
    deadline = time.monotonic() + timeout
    while True:
        try:
            with engine().connect() as conn:
                conn.execute(text("SELECT 1"))
            return
        except Exception as exc:  # noqa: BLE001
            if time.monotonic() > deadline:
                raise
            log.info("waiting for database: %s", exc.__class__.__name__)
            time.sleep(3)


def get_setting(key: str, default: str) -> str:
    row = fetch_one("SELECT value FROM settings WHERE `key` = :k", k=key)
    return row["value"] if row and row["value"] is not None else default


def set_setting(key: str, value: str) -> None:
    execute(
        "INSERT INTO settings (`key`, value, updated_UTC) VALUES (:k, :v, :t) "
        "ON DUPLICATE KEY UPDATE value = VALUES(value), updated_UTC = VALUES(updated_UTC)",
        k=key, v=value, t=utcnow(),
    )
