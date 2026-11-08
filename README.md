# Knowledge Bot

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![MariaDB 12.3 LTS](https://img.shields.io/badge/MariaDB-12.3_LTS-003545?logo=mariadb&logoColor=white)](https://mariadb.org/)
[![Ollama](https://img.shields.io/badge/Ollama-local_LLM-000000?logo=ollama&logoColor=white)](https://ollama.com/)
[![Podman](https://img.shields.io/badge/Podman-rootless_Quadlet-892CA0?logo=podman&logoColor=white)](https://podman.io/)

A private, fully local AI that answers questions about the documents you give it.
Documents are parsed (with OCR for scans), split into chunks, embedded and indexed in MariaDB.
Users then chat with a local LLM that answers **only from those documents** and cites the
source file and page for every claim. Nothing leaves your machine.

## Table of Contents

- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Lifecycle scripts](#lifecycle-scripts)
- [Using the app](#using-the-app)
  - [Uploading documents](#uploading-documents)
  - [Asking questions](#asking-questions)
  - [Users and collections](#users-and-collections)
  - [phpMyAdmin](#phpmyadmin)
- [Configuration](#configuration)
- [How retrieval works](#how-retrieval-works)
- [GPU acceleration](#gpu-acceleration)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- **Many formats**: PDF (text and scanned), DOCX, PPTX, XLSX, HTML, Markdown, CSV, TXT, EML, and images (PNG/JPG/TIFF/BMP/WEBP).
- **Layout-aware parsing** with [Docling](https://github.com/docling-project/docling): headings, tables and page numbers are kept. Tesseract OCR handles scanned pages and images.
- **Hybrid search**: MariaDB's native `VECTOR` HNSW index plus a `FULLTEXT` index, merged with Reciprocal Rank Fusion.
- **Grounded answers** that stream as they are generated, with numbered citations you can click to open the source (PDFs open at the cited page).
- **Multi-user**: admin and user roles, private and public collections, per-user conversation history.
- **Admin UI**: drag-and-drop upload, live indexing status, re-index or delete, user management, model settings, and phpMyAdmin.
- Dark theme by default, with a light toggle. Times are shown in your local time zone and stored in UTC.

[↑ Back to TOC](#table-of-contents)

## Architecture

Everything runs in one rootless Podman pod (`kbot`), managed by Quadlet and systemd (user):

| Container | Image | Role |
|---|---|---|
| `kbot-app` | `localhost/kbot-app` (built from `Containerfile`) | FastAPI web app: auth, chat (SSE), uploads, admin |
| `kbot-worker` | same image, `worker` command | Ingestion queue: parse → OCR → chunk → embed → index |
| `kbot-db` | `mariadb:12.3` (LTS) | Relational data and vector index |
| `kbot-ollama` | `ollama/ollama:0.40.14` | `qwen3:8b` answer model and `bge-m3` embeddings |
| `kbot-phpmyadmin` | `phpmyadmin:5.2` | Database admin UI |

| Port | Published as | Used by |
|---|---|---|
| 10010 | all interfaces, IPv4 + IPv6 | Web app |
| 10011 | `127.0.0.1:10011` and `[::1]:10011` | phpMyAdmin (localhost only) |
| 3306 / 11434 | not published | MariaDB / Ollama, reachable only inside the pod |

Data lives in named volumes: `kbot-db-data`, `kbot-ollama-models` and `kbot-docs` (the uploaded originals).
Credentials are Podman secrets: `kbot-db-root-password`, `kbot-db-password`, `kbot-session-key` and `kbot-admin-password`.

```
browser ──► kbot-app :10010 ──► kbot-db (MariaDB: users, docs, chunks + VECTOR index)
                 │                    ▲
                 └──► kbot-ollama ◄───┤ embeddings / chat
                                      │
upload ──► kbot-docs volume ──► kbot-worker (Docling + Tesseract) ┘
```

[↑ Back to TOC](#table-of-contents)

## Requirements

- Linux with **rootless Podman ≥ 5** (Quadlet) and a systemd user session.
- About 15 GB of free disk: the image is ~5 GB and the models are ~6 GB.
- 16 GB RAM or more is recommended. The 8B model at Q4 needs about 6 GB.
- Optional: an AMD/Intel iGPU or GPU with `/dev/dri` for Vulkan acceleration.

Nothing is installed on the host itself. Builds, Python packages and models all live in containers and named volumes.

[↑ Back to TOC](#table-of-contents)

## Quick start

```bash
scripts/install.sh     # secrets, images, Quadlet units (prints the first admin password)
scripts/start.sh       # starts the pod, pulls the models on first run, prints the URLs
```

Open <http://localhost:10010/> and sign in as `admin` with the password that `install.sh` printed.
Change it under **Account**. If you missed it:

```bash
podman secret inspect --showsecret --format '{{.SecretData}}' kbot-admin-password
```

To keep the services running after you log out, run `loginctl enable-linger $USER`.

[↑ Back to TOC](#table-of-contents)

## Lifecycle scripts

All scripts are in `scripts/`, work from any directory, support `-h`/`--help` and are safe to re-run. They only call `podman` and `systemctl --user`.

| Script | Does |
|---|---|
| `install.sh` | Checks prerequisites, creates secrets, pulls images and records which ones it pulled, builds the app image, copies `quadlet/*` to `~/.config/containers/systemd/`, runs `daemon-reload`. |
| `build.sh` | Builds or rebuilds `localhost/kbot-app:latest` (`--no-cache` for a clean build). |
| `start.sh` | Starts `kbot-pod.service`, pulls the Ollama models if they're missing (`--no-pull` skips this), waits for health, prints the URLs. |
| `stop.sh` | Stops all kbot services and the pod. |
| `restart.sh` | Runs `stop.sh`, then `start.sh`. |
| `uninstall.sh` | Stops everything and removes containers, the pod, built images and their layers, the third-party images this repo pulled (unless something else still uses them), secrets and state files. **Keeps** volumes and Quadlet units unless you pass `--purge` and/or `--remove-quadlets`. Ends with a leftover check and exits non-zero if anything remains. |
| `test.sh` | Runs the unit tests in a throwaway container (`--integration` runs them against the running pod). |
| `common.sh` | Shared names (pod, services, images, volumes, secrets, ports). It is sourced by the other scripts. |

After changing code: `scripts/build.sh && scripts/restart.sh`.

To remove every trace of the pod (the repo checkout stays):

```bash
scripts/uninstall.sh --purge --remove-quadlets
```

[↑ Back to TOC](#table-of-contents)

## Using the app

### Uploading documents

As an admin, open **Documents**, pick a collection, then drop files onto the upload box. Each file is queued. The worker then:

1. parses it with Docling (scanned pages and images go through Tesseract OCR),
2. splits it into heading-aware chunks of about 450 tokens,
3. embeds each chunk with `bge-m3`,
4. stores the chunks in MariaDB.

The status column updates live: `queued` → `processing` → `indexed` (or `failed`, with the error shown).
A file that is already in the same collection (same SHA-256) is skipped.
Use **Re-index** after you change the chunking or OCR settings.

A text PDF takes seconds to process. Scanned documents need OCR, which costs a few seconds per page on CPU.

[↑ Back to TOC](#table-of-contents)

### Asking questions

On the **Chat** page, type a question. The answer streams in with citations like `[1]`. Click a citation, or any answer, to see its sources in the right panel. Each source shows the file name, page, section heading and the matching passage. If the answer isn't in the documents, the bot says so and doesn't guess.

Follow-up questions work: the bot rewrites them into standalone questions before it searches.

[↑ Back to TOC](#table-of-contents)

### Users and collections

- **Admins** manage documents, users and settings, and can search every collection.
- **Users** can chat. They see collections marked *everyone* plus private collections an admin granted them on the **Users** page.
- Each user's conversations are private to them.

[↑ Back to TOC](#table-of-contents)

### phpMyAdmin

phpMyAdmin is at <http://localhost:10011/> and is bound to localhost only. Log in as `kbot` with the DB password:

```bash
podman secret inspect --showsecret --format '{{.SecretData}}' kbot-db-password
```

[↑ Back to TOC](#table-of-contents)

## Configuration

Runtime settings (the answer model, passages per answer, temperature and extra instructions) can be changed on the **Settings** page. Deployment settings are environment variables in `quadlet/*.container`. After changing them, rerun `scripts/install.sh` and then `scripts/restart.sh`.

| Variable | Default | Where | Meaning |
|---|---|---|---|
| `KBOT_LLM_MODEL` | `qwen3:8b` | app | Default answer model (can be overridden on the Settings page) |
| `KBOT_EMBED_MODEL` | `bge-m3` | app, worker | Embedding model. It must output 1024 dimensions, and changing it needs a re-index |
| `KBOT_OCR_LANGS` | `eng` | worker | Tesseract languages, comma-separated (add `tesseract-ocr-<lang>` packages to the `Containerfile`) |
| `KBOT_CHUNK_TOKENS` | `450` | worker | Target chunk size |
| `KBOT_MAX_UPLOAD_MB` | `100` | app | Per-file upload limit |
| `KBOT_SESSION_HOURS` | `12` | app | Sign-in session lifetime |
| `KBOT_COOKIE_SECURE` | `0` | app | Set to `1` when the app is served over HTTPS (behind a reverse proxy) |

To use a different answer model: `podman exec kbot-ollama ollama pull <model>`, then select it on the Settings page.

[↑ Back to TOC](#table-of-contents)

## How retrieval works

1. The question (rewritten as a standalone question if it's a follow-up) is embedded with `bge-m3`.
2. MariaDB returns the 24 nearest chunks (`VEC_DISTANCE_COSINE` on the HNSW index) and the 24 best `FULLTEXT` matches. Both are restricted to the collections the user may access.
3. Reciprocal Rank Fusion merges the two lists, and the top *k* chunks (6 by default) become numbered context passages.
4. The LLM is told to answer only from those passages, cite them, and say *"I couldn't find that in the documents."* when they don't contain the answer.
5. The answer and its sources are saved with the conversation.

All timestamps are stored in UTC (`*_UTC` columns, session `time_zone='+00:00'`). The UI shows them in your local time.

[↑ Back to TOC](#table-of-contents)

## GPU acceleration

`kbot-ollama` gets `/dev/dri` and runs with `OLLAMA_VULKAN=1` and `OLLAMA_IGPU_ENABLE=1`, so AMD/Intel iGPUs (for example the Radeon 780M) are used through Vulkan. Ollama ignores integrated GPUs unless `OLLAMA_IGPU_ENABLE` is set. To check (look for `inference compute ... library=Vulkan`):

```bash
podman logs kbot-ollama 2>&1 | grep -E 'inference compute|offloaded'
```

If Vulkan doesn't work on your GPU, change the image to `docker.io/ollama/ollama:0.40.14-rocm` and add `Environment=HSA_OVERRIDE_GFX_VERSION=11.0.0` (for RDNA3 iGPUs). Ollama falls back to the CPU automatically if no GPU is usable.

[↑ Back to TOC](#table-of-contents)

## Testing

```bash
scripts/test.sh                      # unit tests (no network)
scripts/test.sh --integration        # against the running pod
KBOT_TEST_ADMIN_PASSWORD=... scripts/test.sh --integration   # also tests sign-in + chat
```

[↑ Back to TOC](#table-of-contents)

## Troubleshooting

| Symptom | Check |
|---|---|
| App doesn't start | `systemctl --user status kbot-app` · `podman logs kbot-app` |
| Documents stay `queued` | `podman logs -f kbot-worker`. The worker waits until the `bge-m3` model is available |
| Answers are slow | Check that the GPU is in use (see [GPU acceleration](#gpu-acceleration)), or try a smaller model such as `qwen3:4b` |
| "Not found" for content you know is there | Check that the document shows as `indexed` with a sensible chunk count, raise top-k in Settings, and check the document's collection access |
| Port already in use | Change `PublishPort=` in `quadlet/kbot.pod` and `APP_PORT`/`PMA_PORT` in `scripts/common.sh` |

[↑ Back to TOC](#table-of-contents)

## License

Copyright (C) 2026 UncleJS. This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

See [LICENSE](LICENSE) for the full text.

[↑ Back to TOC](#table-of-contents)

---

© 2026 UncleJS — Licensed under [AGPL-3.0-or-later](https://www.gnu.org/licenses/agpl-3.0.txt)
