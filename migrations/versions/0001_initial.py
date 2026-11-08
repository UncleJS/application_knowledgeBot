# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Initial schema. All date/time columns hold UTC and end in _UTC.

Revision ID: 0001
Revises:
"""
from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TABLE_OPTS = "ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci"


def upgrade() -> None:
    op.execute(f"""
    CREATE TABLE users (
      id INT AUTO_INCREMENT PRIMARY KEY,
      username VARCHAR(64) NOT NULL UNIQUE,
      password_hash VARCHAR(255) NOT NULL,
      role ENUM('admin','user') NOT NULL DEFAULT 'user',
      is_active TINYINT(1) NOT NULL DEFAULT 1,
      created_UTC DATETIME NOT NULL,
      last_login_UTC DATETIME NULL
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE sessions (
      id CHAR(64) PRIMARY KEY,
      user_id INT NOT NULL,
      csrf_token CHAR(64) NOT NULL,
      created_UTC DATETIME NOT NULL,
      expires_UTC DATETIME NOT NULL,
      INDEX ix_sessions_expires (expires_UTC),
      CONSTRAINT fk_sessions_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE collections (
      id INT AUTO_INCREMENT PRIMARY KEY,
      name VARCHAR(128) NOT NULL UNIQUE,
      description VARCHAR(512) NOT NULL DEFAULT '',
      is_public TINYINT(1) NOT NULL DEFAULT 0,
      created_UTC DATETIME NOT NULL
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE collection_access (
      user_id INT NOT NULL,
      collection_id INT NOT NULL,
      PRIMARY KEY (user_id, collection_id),
      CONSTRAINT fk_ca_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
      CONSTRAINT fk_ca_coll FOREIGN KEY (collection_id) REFERENCES collections(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE documents (
      id INT AUTO_INCREMENT PRIMARY KEY,
      collection_id INT NOT NULL,
      filename VARCHAR(255) NOT NULL,
      stored_name VARCHAR(96) NOT NULL,
      mime VARCHAR(127) NOT NULL DEFAULT '',
      size_bytes BIGINT NOT NULL DEFAULT 0,
      sha256 CHAR(64) NOT NULL,
      status ENUM('queued','processing','indexed','failed') NOT NULL DEFAULT 'queued',
      error TEXT NULL,
      pages INT NULL,
      chunk_count INT NOT NULL DEFAULT 0,
      uploaded_by INT NULL,
      uploaded_UTC DATETIME NOT NULL,
      indexed_UTC DATETIME NULL,
      UNIQUE KEY uq_doc_coll_sha (collection_id, sha256),
      CONSTRAINT fk_doc_coll FOREIGN KEY (collection_id) REFERENCES collections(id),
      CONSTRAINT fk_doc_user FOREIGN KEY (uploaded_by) REFERENCES users(id) ON DELETE SET NULL
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE ingest_jobs (
      id INT AUTO_INCREMENT PRIMARY KEY,
      document_id INT NOT NULL,
      status ENUM('queued','running','done','failed') NOT NULL DEFAULT 'queued',
      error TEXT NULL,
      attempts INT NOT NULL DEFAULT 0,
      queued_UTC DATETIME NOT NULL,
      started_UTC DATETIME NULL,
      finished_UTC DATETIME NULL,
      INDEX ix_jobs_status (status, id),
      CONSTRAINT fk_job_doc FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    # Native MariaDB vector column + HNSW index, plus a FULLTEXT index for hybrid search.
    op.execute(f"""
    CREATE TABLE chunks (
      id BIGINT AUTO_INCREMENT PRIMARY KEY,
      document_id INT NOT NULL,
      collection_id INT NOT NULL,
      ord INT NOT NULL,
      page_from INT NULL,
      page_to INT NULL,
      heading VARCHAR(1024) NOT NULL DEFAULT '',
      text MEDIUMTEXT NOT NULL,
      embedding VECTOR(1024) NOT NULL,
      INDEX ix_chunks_doc (document_id, ord),
      INDEX ix_chunks_coll (collection_id),
      FULLTEXT INDEX ft_chunks_text (text),
      VECTOR INDEX vx_chunks_embedding (embedding) M=16 DISTANCE=cosine,
      CONSTRAINT fk_chunk_doc FOREIGN KEY (document_id) REFERENCES documents(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE conversations (
      id INT AUTO_INCREMENT PRIMARY KEY,
      user_id INT NOT NULL,
      title VARCHAR(255) NOT NULL DEFAULT 'New conversation',
      created_UTC DATETIME NOT NULL,
      updated_UTC DATETIME NOT NULL,
      INDEX ix_conv_user (user_id, updated_UTC),
      CONSTRAINT fk_conv_user FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE messages (
      id BIGINT AUTO_INCREMENT PRIMARY KEY,
      conversation_id INT NOT NULL,
      role ENUM('user','assistant') NOT NULL,
      content MEDIUMTEXT NOT NULL,
      sources JSON NULL,
      created_UTC DATETIME NOT NULL,
      INDEX ix_msg_conv (conversation_id, id),
      CONSTRAINT fk_msg_conv FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    ) {TABLE_OPTS}""")

    op.execute(f"""
    CREATE TABLE settings (
      `key` VARCHAR(64) PRIMARY KEY,
      value TEXT NULL,
      updated_UTC DATETIME NOT NULL
    ) {TABLE_OPTS}""")

    op.execute(
        "INSERT INTO collections (name, description, is_public, created_UTC) "
        "VALUES ('General', 'Default collection, visible to every user', 1, UTC_TIMESTAMP())"
    )


def downgrade() -> None:
    for t in ("settings", "messages", "conversations", "chunks", "ingest_jobs",
              "documents", "collection_access", "collections", "sessions", "users"):
        op.execute(f"DROP TABLE IF EXISTS {t}")
