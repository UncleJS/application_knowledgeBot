# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Runtime configuration from environment variables and Podman secret files."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache
from urllib.parse import quote_plus


def _secret(env: str, default: str = "") -> str:
    """Read ENV_FILE (a mounted Podman secret) if set, else ENV, else default."""
    path = os.environ.get(f"{env}_FILE")
    if path and os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            return fh.read().strip()
    return os.environ.get(env, default)


def _int(env: str, default: int) -> int:
    try:
        return int(os.environ.get(env, default))
    except ValueError:
        return default


@dataclass(frozen=True)
class Settings:
    db_host: str = field(default_factory=lambda: os.environ.get("KBOT_DB_HOST", "127.0.0.1"))
    db_port: int = field(default_factory=lambda: _int("KBOT_DB_PORT", 3306))
    db_name: str = field(default_factory=lambda: os.environ.get("KBOT_DB_NAME", "kbot"))
    db_user: str = field(default_factory=lambda: os.environ.get("KBOT_DB_USER", "kbot"))
    db_password: str = field(default_factory=lambda: _secret("KBOT_DB_PASSWORD"))

    # Empty when the secret is missing; the web app refuses to start then (see
    # require_session_key), unless KBOT_DEV=1, which falls back to a fixed dev-only key.
    session_key: str = field(default_factory=lambda: _secret("KBOT_SESSION_KEY")
                             or ("dev-only-key" if os.environ.get("KBOT_DEV", "0") == "1" else ""))
    admin_username: str = field(default_factory=lambda: os.environ.get("KBOT_ADMIN_USER", "admin"))
    admin_password: str = field(default_factory=lambda: _secret("KBOT_ADMIN_PASSWORD"))
    session_hours: int = field(default_factory=lambda: _int("KBOT_SESSION_HOURS", 12))
    cookie_secure: bool = field(
        default_factory=lambda: os.environ.get("KBOT_COOKIE_SECURE", "0") == "1"
    )
    # Reverse proxies whose X-Forwarded-For/-Proto headers are trusted (comma-separated IPs or
    # CIDRs, e.g. "127.0.0.1,10.0.0.0/8"). Empty (the default): proxy headers are ignored.
    trusted_proxies: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            x.strip() for x in os.environ.get("KBOT_TRUSTED_PROXIES", "").split(",") if x.strip()
        )
    )

    ollama_url: str = field(
        default_factory=lambda: os.environ.get("KBOT_OLLAMA_URL", "http://127.0.0.1:11434")
    )
    llm_model: str = field(default_factory=lambda: os.environ.get("KBOT_LLM_MODEL", "qwen3:8b"))
    embed_model: str = field(default_factory=lambda: os.environ.get("KBOT_EMBED_MODEL", "bge-m3"))
    # Seeds only: the DB settings `embed_model` / `embed_dim` are authoritative once the
    # index exists (change them with "Switch embedding model" on the Settings page).
    embed_dim: int = field(default_factory=lambda: _int("KBOT_EMBED_DIM", 1024))

    docs_dir: str = field(default_factory=lambda: os.environ.get("KBOT_DOCS_DIR", "/data/docs"))
    max_upload_mb: int = field(default_factory=lambda: _int("KBOT_MAX_UPLOAD_MB", 100))
    ocr_langs: tuple[str, ...] = field(
        default_factory=lambda: tuple(
            x for x in os.environ.get("KBOT_OCR_LANGS", "eng").split(",") if x.strip()
        )
    )
    chunk_tokens: int = field(default_factory=lambda: _int("KBOT_CHUNK_TOKENS", 450))
    # Parsing runs in a child process that is killed after this many seconds (scaled up for
    # long PDFs: at least 20 s per page).
    parse_timeout_s: int = field(default_factory=lambda: _int("KBOT_PARSE_TIMEOUT_S", 1800))

    def require_session_key(self) -> str:
        """The session HMAC key; fail closed if it is missing (outside KBOT_DEV=1)."""
        if not self.session_key:
            raise RuntimeError(
                "KBOT_SESSION_KEY(_FILE) is not set or empty. Create the kbot-session-key Podman "
                "secret (scripts/install.sh does this), or set KBOT_DEV=1 for local development only."
            )
        return self.session_key

    @property
    def db_url(self) -> str:
        return (
            f"mysql+pymysql://{quote_plus(self.db_user)}:{quote_plus(self.db_password)}"
            f"@{self.db_host}:{self.db_port}/{self.db_name}?charset=utf8mb4"
        )


@lru_cache
def get_settings() -> Settings:
    return Settings()


# File types accepted for upload (extension -> label shown in the UI).
ALLOWED_EXTENSIONS: dict[str, str] = {
    ".pdf": "PDF",
    ".docx": "Word",
    ".pptx": "PowerPoint",
    ".xlsx": "Excel",
    ".html": "HTML",
    ".htm": "HTML",
    ".md": "Markdown",
    ".csv": "CSV",
    ".txt": "Text",
    ".eml": "Email",
    ".png": "Image",
    ".jpg": "Image",
    ".jpeg": "Image",
    ".tif": "Image",
    ".tiff": "Image",
    ".bmp": "Image",
    ".webp": "Image",
}
