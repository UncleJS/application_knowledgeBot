# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
#
# One image for both the web app (CMD app) and the ingestion worker (CMD worker).

FROM docker.io/library/python:3.12-slim-bookworm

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
COPY requirements.txt ./
RUN pip install --extra-index-url https://download.pytorch.org/whl/cpu -r requirements.txt

# Bake the document-layout models and chunker tokenizer into the image (no runtime downloads).
RUN docling-tools models download layout tableformer -o "$DOCLING_ARTIFACTS_PATH" \
 && python -c "from transformers import AutoTokenizer; AutoTokenizer.from_pretrained('sentence-transformers/all-MiniLM-L6-v2')" \
 && chmod -R a+rX /opt/hf "$DOCLING_ARTIFACTS_PATH"

ENV HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1

RUN useradd --uid 1000 --create-home --shell /usr/sbin/nologin kbot \
 && mkdir -p /data/docs && chown kbot:kbot /data/docs

COPY pyproject.toml alembic.ini entrypoint.sh ./
COPY migrations ./migrations
COPY app ./app
COPY tests ./tests
RUN chmod +x /app/entrypoint.sh

USER kbot
EXPOSE 10010
ENTRYPOINT ["/app/entrypoint.sh"]
CMD ["app"]
