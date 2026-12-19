# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
#
# One image for both the web app (CMD app) and the ingestion worker (CMD worker).

FROM docker.io/library/python:3.12-slim-bookworm AS base

# Label first so every intermediate layer image carries it (lets uninstall.sh find them).
LABEL io.kbot.project="knowledgebot" \
      org.opencontainers.image.title="kbot-app" \
      org.opencontainers.image.licenses="AGPL-3.0-or-later"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    HF_HOME=/opt/hf \
    DOCLING_ARTIFACTS_PATH=/opt/docling-models \
    OMP_NUM_THREADS=8

RUN apt-get update \
 && apt-get install -y --no-install-recommends \
      tesseract-ocr tesseract-ocr-eng tesseract-ocr-osd \
      libgl1 libglib2.0-0 libmagic1 curl \
 && rm -rf /var/lib/apt/lists/*

# CPU-only torch first, so docling doesn't drag in multi-GB CUDA wheels.
RUN pip install --index-url https://download.pytorch.org/whl/cpu torch torchvision

WORKDIR /app
# requirements.lock (from scripts/lock.sh) gives reproducible builds; fall back to requirements.txt.
COPY requirements.tx[t] requirements.loc[k] ./
RUN if [ -f requirements.lock ]; then REQ=requirements.lock; else REQ=requirements.txt; fi \
 && pip install --extra-index-url https://download.pytorch.org/whl/cpu -r "$REQ"

# Bake the document-layout models, chunker tokenizer and reranker into the image (no runtime downloads).
RUN docling-tools models download layout tableformer -o "$DOCLING_ARTIFACTS_PATH" \
 && python -c "from transformers import AutoTokenizer; AutoTokenizer.from_pretrained('BAAI/bge-m3')" \
 && python -c "from huggingface_hub import snapshot_download; snapshot_download('BAAI/bge-reranker-v2-m3', allow_patterns=['*.json','*.txt','*.model','*.safetensors','tokenizer*','sentencepiece*'])" \
 && chmod -R a+rX /opt/hf "$DOCLING_ARTIFACTS_PATH"

ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin kbot \
 && mkdir -p /data/docs && chown kbot:kbot /data/docs

COPY pyproject.toml alembic.ini entrypoint.sh ./
COPY migrations ./migrations
COPY app ./app
RUN chmod +x /app/entrypoint.sh

EXPOSE 10010
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["app"]

# ---------------------------------------------------------------- test target
# scripts/build.sh builds this with --target test (tag localhost/kbot-app:test):
# adds pytest, tests/ and eval/. It is never the shipped image.
FROM base AS test
RUN pip install "pytest>=8.3"
COPY tests ./tests
COPY eval ./eval
USER kbot

# ---------------------------------------------------------------- runtime (default, last stage)
FROM base AS runtime
USER kbot
