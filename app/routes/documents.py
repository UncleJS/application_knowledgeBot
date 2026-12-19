# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Document library: upload, status, re-index, delete, download; collections management."""

from __future__ import annotations

import hashlib
import logging
import mimetypes
import secrets
from pathlib import Path

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from app import auth, db
from app.config import ALLOWED_EXTENSIONS, get_settings
from app.middleware import MAX_FILES_PER_UPLOAD
from app.rag.retrieve import allowed_collection_ids
from app.web import redirect, render

router = APIRouter()
log = logging.getLogger("kbot.documents")

# Types the browser may show inline. Everything else (and anything not listed, such as SVG or
# HTML, which can run script) is sent as an attachment.
INLINE_MIME = frozenset({"application/pdf", "text/plain", "image/png", "image/jpeg", "image/webp",
                         "image/bmp", "image/tiff"})
# File responses: sandboxed (no script, unique origin) for everything except PDF. Chrome's
# built-in PDF viewer refuses to render a document served with `sandbox`, so PDFs get a policy
# that leaves the viewer alone; PDF JavaScript runs inside the viewer's own sandbox (PDFium,
# pdf.js), not with this origin's privileges.
FILE_CSP = "sandbox; default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; media-src 'self'"
PDF_CSP = "frame-ancestors 'self'; base-uri 'none'; form-action 'none'"


# Fixed types for the accepted extensions, so the answer doesn't depend on the image's
# /etc/mime.types (e.g. image/x-ms-bmp vs image/bmp).
_MIME_BY_EXT = {".pdf": "application/pdf", ".txt": "text/plain", ".png": "image/png",
                ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
                ".bmp": "image/bmp", ".tif": "image/tiff", ".tiff": "image/tiff",
                ".html": "text/html", ".htm": "text/html", ".md": "text/markdown",
                ".csv": "text/csv", ".eml": "message/rfc822"}


def mime_for(filename: str) -> str:
    """MIME type from the file's (validated) extension, never from the client's Content-Type."""
    ext = Path(filename).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return "application/octet-stream"
    return (_MIME_BY_EXT.get(ext) or mimetypes.guess_type(f"x{ext}", strict=False)[0]
            or "application/octet-stream")


def file_disposition(filename: str) -> tuple[str, str, str]:
    """(media type, inline|attachment, CSP) for serving a stored document.

    Decided from the stored filename's extension, so rows saved with a client-supplied MIME
    type (e.g. image/svg+xml on an .png) can't get an unsafe inline response.
    """
    mime = mime_for(filename)
    if mime not in INLINE_MIME:
        return mime, "attachment", FILE_CSP
    return mime, "inline", PDF_CSP if mime == "application/pdf" else FILE_CSP


def _collections() -> list[dict]:
    return db.fetch_all(
        "SELECT c.*, (SELECT COUNT(*) FROM documents d WHERE d.collection_id = c.id) AS doc_count "
        "FROM collections c ORDER BY c.name")


def _documents() -> list[dict]:
    return db.fetch_all(
        "SELECT d.id, d.filename, d.size_bytes, d.status, d.error, d.progress, d.pages, d.chunk_count, "
        "d.uploaded_UTC, d.indexed_UTC, c.name AS collection, u.username AS uploader "
        "FROM documents d JOIN collections c ON c.id = d.collection_id "
        "LEFT JOIN users u ON u.id = d.uploaded_by ORDER BY d.id DESC")


@router.get("/documents")
async def documents_page(request: Request, _admin=Depends(auth.require_admin)):
    return render(request, "documents.html",
                  collections=await run_in_threadpool(_collections),
                  documents=await run_in_threadpool(_documents),
                  allowed=", ".join(sorted(ALLOWED_EXTENSIONS)),
                  max_mb=get_settings().max_upload_mb, max_files=MAX_FILES_PER_UPLOAD)


@router.get("/documents/table")
async def documents_table(request: Request, _admin=Depends(auth.require_admin)):
    return render(request, "_documents_table.html", documents=await run_in_threadpool(_documents))


def _store_upload(upload: UploadFile, collection_id: int, user_id: int) -> str:
    """Save one upload, de-duplicate by SHA-256 and queue it. Returns a status line."""
    s = get_settings()
    name = Path(upload.filename or "upload").name[:255]
    ext = Path(name).suffix.lower()
    if ext not in ALLOWED_EXTENSIONS:
        return f"{name}: skipped (unsupported type {ext or 'none'})"
    stored = f"{secrets.token_hex(16)}{ext}"
    dest = Path(s.docs_dir) / stored
    limit = s.max_upload_mb * 1024 * 1024
    digest, size = hashlib.sha256(), 0
    with open(dest, "wb") as out:
        while chunk := upload.file.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                out.close()
                dest.unlink(missing_ok=True)
                return f"{name}: skipped (over {s.max_upload_mb} MB)"
            digest.update(chunk)
            out.write(chunk)
    sha = digest.hexdigest()
    mime = mime_for(name)
    now = db.utcnow()
    try:
        if db.fetch_one("SELECT id FROM documents WHERE collection_id = :c AND sha256 = :s",
                        c=collection_id, s=sha):
            dest.unlink(missing_ok=True)
            return f"{name}: skipped (already in this collection)"
        # Document row and its job in one transaction: no document without a job.
        with db.engine().begin() as conn:
            doc_id = conn.execute(text(
                "INSERT INTO documents (collection_id, filename, stored_name, mime, size_bytes, "
                "sha256, status, uploaded_by, uploaded_UTC) "
                "VALUES (:c, :f, :st, :m, :sz, :sha, 'queued', :u, :n)"),
                {"c": collection_id, "f": name, "st": stored, "m": mime[:127], "sz": size,
                 "sha": sha, "u": user_id, "n": now}).lastrowid
            conn.execute(text("INSERT INTO ingest_jobs (document_id, status, queued_UTC) "
                              "VALUES (:d, 'queued', :n)"), {"d": doc_id, "n": now})
    except IntegrityError as exc:
        dest.unlink(missing_ok=True)
        if "uq_doc_coll_sha" in str(exc.orig):  # same file uploaded concurrently
            return f"{name}: skipped (already in this collection)"
        log.warning("upload of %s failed: %s", name, exc.orig)
        return f"{name}: skipped (the collection no longer exists)"
    except BaseException:
        dest.unlink(missing_ok=True)  # never leave an orphaned file behind
        raise
    return f"{name}: queued"


@router.post("/documents/upload")
async def upload(request: Request, admin=Depends(auth.csrf_admin)):
    # Usually already parsed (and cached) by the CSRF check; the body size middleware caps it.
    form = await request.form()
    try:
        collection_id = int(form.get("collection_id", 0))
    except ValueError:
        collection_id = 0
    if not await run_in_threadpool(db.fetch_one, "SELECT id FROM collections WHERE id = :c",
                                   c=collection_id):
        return redirect("/documents", err="Choose a collection.")
    files = [f for f in form.getlist("files") if isinstance(f, UploadFile) and f.filename]
    if not files:
        return redirect("/documents", err="No files selected.")
    if len(files) > MAX_FILES_PER_UPLOAD:
        return redirect("/documents", err=f"Upload at most {MAX_FILES_PER_UPLOAD} files at a time.")
    results = [await run_in_threadpool(_store_upload, f, collection_id, admin["id"]) for f in files]
    queued = sum(r.endswith(": queued") for r in results)
    skipped = [r for r in results if not r.endswith(": queued")]
    msg = f"{queued} file(s) queued for indexing."
    if skipped:
        msg += " " + "; ".join(skipped[:10])
    return redirect("/documents", msg=msg)


@router.post("/documents/{doc_id}/reindex")
async def reindex(doc_id: int, _admin=Depends(auth.csrf_admin)):
    def go() -> bool:
        if not db.fetch_one("SELECT id FROM documents WHERE id = :d", d=doc_id):
            return False
        now = db.utcnow()
        db.execute("UPDATE documents SET status = 'queued', error = NULL WHERE id = :d", d=doc_id)
        db.execute("INSERT INTO ingest_jobs (document_id, status, queued_UTC) "
                   "VALUES (:d, 'queued', :n)", d=doc_id, n=now)
        return True
    ok = await run_in_threadpool(go)
    return redirect("/documents", msg="Re-index queued." if ok else "", err="" if ok else "Not found.")


@router.post("/documents/{doc_id}/delete")
async def delete_document(doc_id: int, _admin=Depends(auth.csrf_admin)):
    def go() -> str | None:
        row = db.fetch_one("SELECT filename, stored_name FROM documents WHERE id = :d", d=doc_id)
        if not row:
            return None
        db.execute("DELETE FROM documents WHERE id = :d", d=doc_id)  # chunks/jobs cascade
        (Path(get_settings().docs_dir) / row["stored_name"]).unlink(missing_ok=True)
        return row["filename"]
    name = await run_in_threadpool(go)
    return redirect("/documents", msg=f"Deleted {name}." if name else "", err="" if name else "Not found.")


@router.get("/documents/{doc_id}/file")
async def download(doc_id: int, user=Depends(auth.current_user)):
    row = await run_in_threadpool(
        db.fetch_one, "SELECT filename, stored_name, mime, collection_id FROM documents WHERE id = :d",
        d=doc_id)
    if not row or row["collection_id"] not in await run_in_threadpool(allowed_collection_ids, user):
        return JSONResponse({"error": "not found"}, status_code=404)
    path = Path(get_settings().docs_dir) / row["stored_name"]
    if not path.is_file():
        return JSONResponse({"error": "file missing"}, status_code=404)
    mime, disposition, csp = file_disposition(row["filename"])
    return FileResponse(path, media_type=mime, filename=row["filename"],
                        content_disposition_type=disposition,
                        headers={"Content-Security-Policy": csp,
                                 "X-Content-Type-Options": "nosniff"})


# ---------------------------------------------------------------- collections
@router.post("/collections")
async def create_collection(name: str = Form(...), description: str = Form(""),
                            is_public: str = Form(""), _admin=Depends(auth.csrf_admin)):
    name = name.strip()[:128]
    if not name:
        return redirect("/documents", err="Collection name is required.")
    if await run_in_threadpool(db.fetch_one, "SELECT id FROM collections WHERE name = :n", n=name):
        return redirect("/documents", err=f"Collection '{name}' already exists.")
    try:
        await run_in_threadpool(
            db.execute, "INSERT INTO collections (name, description, is_public, created_UTC) "
            "VALUES (:n, :d, :p, :t)", n=name, d=description.strip()[:512],
            p=1 if is_public else 0, t=db.utcnow())
    except IntegrityError:  # created concurrently
        return redirect("/documents", err=f"Collection '{name}' already exists.")
    return redirect("/documents", msg=f"Collection '{name}' created.")


@router.post("/collections/{coll_id}/update")
async def update_collection(coll_id: int, description: str = Form(""), is_public: str = Form(""),
                            _admin=Depends(auth.csrf_admin)):
    await run_in_threadpool(db.execute,
                            "UPDATE collections SET description = :d, is_public = :p WHERE id = :c",
                            d=description.strip()[:512], p=1 if is_public else 0, c=coll_id)
    return redirect("/documents", msg="Collection updated.")


@router.post("/collections/{coll_id}/delete")
async def delete_collection(coll_id: int, _admin=Depends(auth.csrf_admin)):
    row = await run_in_threadpool(
        db.fetch_one, "SELECT (SELECT COUNT(*) FROM documents WHERE collection_id = :c) AS n, "
        "(SELECT COUNT(*) FROM collections) AS total", c=coll_id)
    if row["n"]:
        return redirect("/documents", err="Delete or move the collection's documents first.")
    if row["total"] <= 1:
        return redirect("/documents", err="At least one collection must remain.")
    try:
        await run_in_threadpool(db.execute, "DELETE FROM collections WHERE id = :c", c=coll_id)
    except IntegrityError:  # a document was uploaded into it meanwhile (fk_doc_coll)
        return redirect("/documents", err="Delete or move the collection's documents first.")
    return redirect("/documents", msg="Collection deleted.")

