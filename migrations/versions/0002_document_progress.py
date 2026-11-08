# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Add documents.progress: the worker's current step, shown while a document is processing."""

from alembic import op

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("ALTER TABLE documents ADD COLUMN progress VARCHAR(200) NULL AFTER error")


def downgrade() -> None:
    op.execute("ALTER TABLE documents DROP COLUMN progress")
