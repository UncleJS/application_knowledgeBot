# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Worker heartbeat on ingest_jobs, and record the embedding model/dimension in settings.

`embed_model` / `embed_dim` are seeded from KBOT_EMBED_MODEL / KBOT_EMBED_DIM (defaults bge-m3 /
1024), i.e. the model the existing index was built with. From now on the DB rows are
authoritative; the env vars only seed a fresh install.

Revision ID: 0003
Revises: 0002
"""
import os
import re

import sqlalchemy as sa
from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Every step is idempotent (IF [NOT] EXISTS / INSERT IGNORE): MariaDB DDL auto-commits, so a
    # run that failed half-way must be safe to repeat.
    op.execute("ALTER TABLE ingest_jobs ADD COLUMN IF NOT EXISTS heartbeat_UTC DATETIME NULL "
               "AFTER finished_UTC")
    model = os.environ.get("KBOT_EMBED_MODEL", "bge-m3").strip() or "bge-m3"
    bind = op.get_bind()
    # The column type is the truth for the dimension (0001 created VECTOR(1024)).
    col = bind.execute(sa.text("SHOW COLUMNS FROM chunks LIKE 'embedding'")).first()
    m = re.search(r"vector\((\d+)\)", str(col[1]).lower()) if col else None
    try:
        env_dim = int(os.environ.get("KBOT_EMBED_DIM", "1024"))
    except ValueError:
        env_dim = 1024
    dim = int(m.group(1)) if m else env_dim
    empty = bind.execute(sa.text("SELECT COUNT(*) FROM chunks")).scalar() == 0
    if empty and 1 <= env_dim <= 16383 and env_dim != dim:
        # Fresh install with a non-default embedding model: size the column to match.
        op.execute("ALTER TABLE chunks DROP INDEX IF EXISTS vx_chunks_embedding")
        op.execute(f"ALTER TABLE chunks MODIFY embedding VECTOR({env_dim}) NOT NULL")
        dim = env_dim
    # Unconditional, so a re-run after a failure between the DROP and here restores the index.
    op.execute("ALTER TABLE chunks ADD VECTOR INDEX IF NOT EXISTS vx_chunks_embedding (embedding) "
               "M=16 DISTANCE=cosine")
    for key, value in (("embed_model", model), ("embed_dim", str(dim)), ("embed_switching", "0")):
        bind.execute(
            sa.text("INSERT IGNORE INTO settings (`key`, value, updated_UTC) "
                    "VALUES (:k, :v, UTC_TIMESTAMP())"),
            {"k": key, "v": value},
        )


def downgrade() -> None:
    op.execute("DELETE FROM settings WHERE `key` IN ('embed_model', 'embed_dim', 'embed_switching')")
    op.execute("ALTER TABLE ingest_jobs DROP COLUMN IF EXISTS heartbeat_UTC")
