# Knowledge Bot

[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)
[![Python 3.12](https://img.shields.io/badge/Python-3.12-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-009688?logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![MariaDB 12.3.4 LTS](https://img.shields.io/badge/MariaDB-12.3.4_LTS-003545?logo=mariadb&logoColor=white)](https://mariadb.org/)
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
  - [Settings page](#settings-page)
  - [Limits](#limits)
- [How retrieval works](#how-retrieval-works)
- [GPU acceleration](#gpu-acceleration)
- [Security and network exposure](#security-and-network-exposure)
- [Evaluating answer quality](#evaluating-answer-quality)
  - [Question file format](#question-file-format)
  - [Running the eval](#running-the-eval)
  - [Metrics](#metrics)
  - [A/B workflow](#ab-workflow)
- [Upgrading](#upgrading)
- [Testing](#testing)
- [Troubleshooting](#troubleshooting)
- [License](#license)

## Features

- **Many formats**: PDF (text and scanned), DOCX, PPTX, XLSX, HTML, Markdown, CSV, TXT, EML, and images (PNG/JPG/TIFF/BMP/WEBP).
- **Layout-aware parsing** with [Docling](https://github.com/docling-project/docling) 2.159.x: headings, tables and page numbers are kept. Tesseract OCR handles scanned pages and images.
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
| `kbot-worker` | same image, `worker` command | Ingestion queue: parse (Docling 2.159.x + Tesseract, in a timed child process) → chunk → embed → index |
| `kbot-db` | `mariadb:12.3.4` (LTS) | Relational data and vector index |
| `kbot-ollama` | `ollama/ollama:0.40.24` | `qwen3:8b` answer model and `bge-m3` embeddings |
| `kbot-phpmyadmin` | `phpmyadmin:5.2` | Database admin UI |

| Port | Published as | Used by |
|---|---|---|
| 10010 | all interfaces, IPv4 + IPv6 | Web app |
| 10011 | `127.0.0.1:10011` and `[::1]:10011` | phpMyAdmin (localhost only) |
| 3306 / 11434 | not published | MariaDB / Ollama, reachable only inside the pod |

Data lives in named volumes: `kbot-db-data`, `kbot-ollama-models` and `kbot-docs` (the uploaded originals).
Credentials are Podman secrets: `kbot-db-root-password`, `kbot-db-password`, `kbot-session-key` and `kbot-admin-password`.

```mermaid
flowchart LR
    browser([Browser]) -->|HTTP :10010| app[kbot-app<br/>FastAPI + reranker]
    app -->|users, docs, chunks, VECTOR search| db[(kbot-db<br/>MariaDB)]
    app -->|chat, query embeddings| ollama[kbot-ollama]
    app -->|upload| docs[(kbot-docs volume)]
    docs --> worker[kbot-worker<br/>Docling + Tesseract<br/>timed child process]
    worker -->|chunk embeddings| ollama
    worker -->|chunks + vectors| db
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
| `install.sh` | Checks prerequisites, creates secrets, pulls images and records which ones it pulled, builds the app image, copies `quadlet/*` to `~/.config/containers/systemd/`, runs `daemon-reload`. If a kept `kbot-db-data` volume already exists, it re-syncs the database password with the new secret so the app isn't locked out. Existing app users keep their passwords; the printed admin password only applies to a fresh database. |
| `build.sh` | Builds or rebuilds `localhost/kbot-app:latest` (`--no-cache` for a clean build). `--test-image` also builds `localhost/kbot-app:test` (adds pytest, `tests/` and `eval/`). |
| `lock.sh` | Regenerates `requirements.lock` (fully pinned) from `requirements.txt` with pip-compile in a throwaway container. The `Containerfile` uses the lock file if present. |
| `start.sh` | Starts `kbot-pod.service`, pulls the Ollama models if they're missing (`--no-pull` skips this), waits for health, prints the URLs. `--models "qwen3.5:9b granite4.2:8b"` also pulls extra models (space-separated); `--model x` does the same for one model and can be repeated. |
| `stop.sh` | Stops all kbot services and the pod. |
| `restart.sh` | Runs `stop.sh`, then `start.sh`. |
| `uninstall.sh` | Stops everything and removes containers, the pod, built images and their layers, the third-party images this repo pulled (unless something else still uses them), secrets and state files. **Keeps** volumes and Quadlet units unless you pass `--purge` and/or `--remove-quadlets`. Ends with a stricter leftover check (containers, pods, images, volumes, networks, secrets and the unit directory, filtered to kbot names), reports what it finds and exits non-zero if anything remains. |
| `test.sh` | Runs the unit tests in a throwaway container from `localhost/kbot-app:test` (`--build` rebuilds it first). `--integration` runs the integration tests in the running pod. `--eval` runs the retrieval/answer eval (see [Evaluating answer quality](#evaluating-answer-quality)). Extra pytest arguments go after `--`. |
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

Runtime settings are changed on the **Settings** page. Deployment settings are environment variables in `quadlet/*.container`. After changing them, rerun `scripts/install.sh` and then `scripts/restart.sh`.

| Variable | Default | Where | Meaning |
|---|---|---|---|
| `KBOT_LLM_MODEL` | `qwen3:8b` | app | Default answer model (overridden by the Settings page) |
| `KBOT_EMBED_MODEL` | `bge-m3` | app, worker | Embedding model. Seeds a fresh install only; afterwards the database setting is authoritative |
| `KBOT_EMBED_DIM` | `1024` | app, worker | Embedding dimension. Seeds a fresh install only, like `KBOT_EMBED_MODEL` |
| `KBOT_RERANK_MODEL` | `BAAI/bge-reranker-v2-m3` | app | Cross-encoder reranker (runs inside `kbot-app`) |
| `KBOT_OCR_LANGS` | `eng` | worker | Tesseract languages, comma-separated (add `tesseract-ocr-<lang>` packages to the `Containerfile`) |
| `KBOT_CHUNK_TOKENS` | `450` | worker | Target chunk size |
| `KBOT_PARSE_TIMEOUT_S` | `1800` | worker | Parse timeout per document. The effective limit is max(this value, 20 s x PDF pages) |
| `KBOT_MAX_UPLOAD_MB` | `100` | app | Per-file upload limit |
| `KBOT_SESSION_HOURS` | `12` | app | Sign-in session lifetime |
| `KBOT_COOKIE_SECURE` | `0` | app | Set to `1` when the app is served over HTTPS (behind a reverse proxy) |
| `KBOT_TRUSTED_PROXIES` | empty | app | Comma-separated IPs/CIDRs of reverse proxies. Empty means `X-Forwarded-*` headers are ignored |
| `KBOT_DEV` | `0` | app | `1` allows a fixed dev-only session key. Otherwise the app refuses to start without the `kbot-session-key` secret |

To use another answer model: `scripts/start.sh --model <model>` (or `podman exec kbot-ollama ollama pull <model>`), then select it on the Settings page.

[↑ Back to TOC](#table-of-contents)

### Settings page

- **Answer model**: a picker of the models installed in Ollama.
- **Passages per answer**: how many passages go to the LLM (default 6).
- **Temperature**.
- **num_ctx**: context window, default 16384 (range 2048-131072).
- **Reranker**: on/off toggle, and a **min score** (default 0.05). If every passage scores below it, the bot answers "not found" without calling the LLM.
- **Extra instructions**: appended to the system prompt.
- **Switch embedding model**: re-indexes every document with the new model. Type the model name again to confirm. Chat is paused until the switch finishes.

[↑ Back to TOC](#table-of-contents)

### Limits

- 20 files per upload.
- Request body cap: `KBOT_MAX_UPLOAD_MB` x 20 + 1 MB for uploads, 64 KB for everything else.
- `/healthz` shows details to admins only.

[↑ Back to TOC](#table-of-contents)

## How retrieval works

1. The question (rewritten as a standalone question if it's a follow-up) is embedded with the active embedding model (`bge-m3` by default).
2. MariaDB returns up to 40 nearest chunks (`VEC_DISTANCE_COSINE` on the HNSW index) and the 40 best `FULLTEXT` matches. Both are restricted to the collections the user may access. For restricted collections the vector search over-fetches, so the filter doesn't starve the result list.
3. Reciprocal Rank Fusion merges the two lists into 40 hybrid candidates.
4. The cross-encoder reranker (`BAAI/bge-reranker-v2-m3`, inside `kbot-app`) rescores the candidates. The top *k* (6 by default) become numbered passages. If every passage scores below the minimum score, the bot says it found nothing and skips the LLM.
5. A token budget fits the prompt into `num_ctx`: it drops the oldest history first, then the lowest-ranked passages. Citation markers are stripped from history so old numbers don't clash with the new ones.
6. The LLM is told to answer only from the passages, cite them, and say *"I couldn't find that in the documents."* when they don't contain the answer.
7. The answer and its sources are saved with the conversation.

All timestamps are stored in UTC (`*_UTC` columns, session `time_zone='+00:00'`). The UI shows them in your local time.

[↑ Back to TOC](#table-of-contents)

## GPU acceleration

`kbot-ollama` gets `/dev/dri` and runs with `OLLAMA_VULKAN=1` and `OLLAMA_IGPU_ENABLE=1`, so AMD/Intel iGPUs (for example the Radeon 780M) are used through Vulkan. Ollama ignores integrated GPUs unless `OLLAMA_IGPU_ENABLE` is set. To check (look for `inference compute ... library=Vulkan`):

```bash
podman logs kbot-ollama 2>&1 | grep -E 'inference compute|offloaded'
```

If Vulkan doesn't work on your GPU, change the image to `docker.io/ollama/ollama:0.40.24-rocm` and add `Environment=HSA_OVERRIDE_GFX_VERSION=11.0.0` (for RDNA3 iGPUs). Ollama falls back to the CPU automatically if no GPU is usable.

[↑ Back to TOC](#table-of-contents)

## Security and network exposure

- By default the app is published on **all interfaces over plain HTTP** (port 10010). On anything but a trusted LAN, put a TLS reverse proxy in front of it, set `KBOT_COOKIE_SECURE=1`, and set `KBOT_TRUSTED_PROXIES` to the proxy's IP so client addresses are read from `X-Forwarded-*`. Without it those headers are ignored.
- A strict Content-Security-Policy is sent on every page.
- Sign-in is rate limited: 10 failed attempts per IP and 30 per username in 5 minutes. Attempts are counted before the password check, so parallel requests can't get around the limit.
- MariaDB and Ollama are never published outside the pod. phpMyAdmin is bound to localhost.

[↑ Back to TOC](#table-of-contents)

## Evaluating answer quality

The eval runs inside the running pod and uses the same retrieval code and prompt as chat, so results match what users see.

### Question file format

`eval/questions.jsonl` has one JSON object per line (copy `eval/questions.sample.jsonl` to start):

| Field | Required | Meaning |
|---|---|---|
| `question` | yes | The question to ask |
| `expected_filename` | yes | The file that holds the answer |
| `expected_pages` | no | List of page numbers where the answer is |
| `key_facts` | yes | Short facts the answer must state |

```json
{"question": "What is the notice period?", "expected_filename": "service-agreement.pdf", "expected_pages": [4], "key_facts": ["30 days", "written notice"]}
```

[↑ Back to TOC](#table-of-contents)

### Running the eval

```bash
scripts/test.sh --eval
scripts/test.sh --eval -- --k 6 --no-rerank --model qwen3.5:9b --judge-model qwen3.5:9b --out run1
```

Options: `--questions PATH`, `--k N`, `--no-rerank`, `--model X` (answer model), `--judge-model X`, `--collections`, `--json`, `--out NAME` (writes `eval/reports/NAME.md` and `eval/reports/NAME.json` in the repo; that folder is git-ignored). The report is also printed to the terminal.

[↑ Back to TOC](#table-of-contents)

### Metrics

- **recall@k**: share of questions where the expected file (and pages, if given) is among the top *k* passages.
- **MRR**: mean of 1/rank of the first matching passage.
- **faithfulness**: the local LLM judges whether every claim is supported by the passages (`yes`, `partial`, `no`).
- **key-fact coverage**: share of `key_facts` the answer states.
- **citation validity**: share of citations that point to a passage that was actually given.

[↑ Back to TOC](#table-of-contents)

### A/B workflow

1. Write 30 or more questions about your own documents.
2. Pull the candidates: `scripts/start.sh --models "qwen3.5:9b granite4.2:8b"`.
3. Run the eval once per answer model (`qwen3:8b`, `qwen3.5:9b`, `granite4.2:8b`) with the same `--judge-model` and compare faithfulness and key-fact coverage. Run once with `--no-rerank` to see what the reranker adds.
4. For embeddings, run the eval, then switch the model on the Settings page (for example `bge-m3` to `qwen3-embedding:0.6b`; the app detects the new model's dimension and rebuilds the vector column). All documents are re-indexed. Run the eval again and compare recall@k and MRR.
5. Keep the winner.

[↑ Back to TOC](#table-of-contents)

## Upgrading

After this update, **re-index existing documents**: the chunker now uses the `bge-m3` tokenizer, so old chunk boundaries differ. Rebuild and restart with `scripts/build.sh && scripts/restart.sh`, then re-index everything: run **Switch embedding model** on the Settings page with the current model (`bge-m3`), or use **Re-index** per document on the Documents page. If you kept the `kbot-db-data` volume, `scripts/install.sh` re-syncs the database password for you.

[↑ Back to TOC](#table-of-contents)

## Testing

```bash
scripts/test.sh                      # unit tests (no network)
scripts/test.sh --integration        # against the running pod
scripts/test.sh --eval               # retrieval/answer eval (see Evaluating answer quality)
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
| Document failed with "gave up after 3 attempts" | The worker crashed or timed out three times. See `podman logs kbot-worker`, then fix the file or raise `KBOT_PARSE_TIMEOUT_S` and click **Re-index** |
| Parse timeout on a big document | The limit is max(`KBOT_PARSE_TIMEOUT_S`, 20 s x PDF pages). Raise `KBOT_PARSE_TIMEOUT_S` and re-index |
| Chat is paused | An embedding-model switch is running or didn't finish. Wait for re-indexing to complete, or fix the cause (for example the model isn't pulled) and run the switch again on the Settings page |
| Port already in use | Change `PublishPort=` in `quadlet/kbot.pod` and `APP_PORT`/`PMA_PORT` in `scripts/common.sh` |

[↑ Back to TOC](#table-of-contents)

## License

Copyright (C) 2026 UncleJS. This program is free software: you can redistribute it and/or modify it under the terms of the GNU Affero General Public License as published by the Free Software Foundation, either version 3 of the License, or (at your option) any later version.

See [LICENSE](LICENSE) for the full text.

[↑ Back to TOC](#table-of-contents)

---

© 2026 UncleJS — Licensed under [AGPL-3.0-or-later](https://www.gnu.org/licenses/agpl-3.0.txt)
