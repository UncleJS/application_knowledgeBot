# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 UncleJS
"""Turn an uploaded file into chunks. Docling handles PDF/Office/HTML/MD/CSV/images (with
Tesseract OCR for scans); plain text and email use the simple splitter."""

from __future__ import annotations

import email
import email.policy
import html
import logging
import os
import re
from functools import lru_cache
from pathlib import Path

from app.config import get_settings
from app.ingest.chunk import Chunk, split_text

log = logging.getLogger(__name__)

TOKENIZER_ID = "sentence-transformers/all-MiniLM-L6-v2"
DOCLING_EXTS = {".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm", ".md", ".csv",
                ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}


@lru_cache(maxsize=2)
def _converter(ocr: bool):
    """Docling converter; `ocr=False` skips Tesseract for PDFs that already have a text layer."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions, TesseractCliOcrOptions
    from docling.document_converter import DocumentConverter, ImageFormatOption, PdfFormatOption

    s = get_settings()
    opts = PdfPipelineOptions()
    opts.artifacts_path = os.environ.get("DOCLING_ARTIFACTS_PATH") or None
    opts.do_ocr = ocr
    opts.do_table_structure = True
    if ocr:
        opts.ocr_options = TesseractCliOcrOptions(lang=list(s.ocr_langs) or ["eng"])
    return DocumentConverter(format_options={
        InputFormat.PDF: PdfFormatOption(pipeline_options=opts),
        InputFormat.IMAGE: ImageFormatOption(pipeline_options=opts),
    })


def pdf_needs_ocr(path: Path, min_chars: int = 50, min_share: float = 0.9) -> bool:
    """True unless at least `min_share` of the pages already carry a real text layer."""
    try:
        import pypdfium2

        pdf = pypdfium2.PdfDocument(str(path))
        try:
            n = len(pdf)
            with_text = sum(len(pdf[i].get_textpage().get_text_range().strip()) >= min_chars
                            for i in range(n))
        finally:
            pdf.close()
    except Exception:  # noqa: BLE001 - unreadable text layer: let OCR decide
        log.warning("could not read text layer of %s; using OCR", path.name, exc_info=True)
        return True
    return n == 0 or with_text / n < min_share


@lru_cache(maxsize=1)
def _chunker():
    from docling.chunking import HybridChunker

    max_tokens = get_settings().chunk_tokens
    try:  # docling-core >= 2.8 tokenizer API
        from docling_core.transforms.chunker.tokenizer.huggingface import HuggingFaceTokenizer
        from transformers import AutoTokenizer

        tok = HuggingFaceTokenizer(tokenizer=AutoTokenizer.from_pretrained(TOKENIZER_ID),
                                   max_tokens=max_tokens)
        return HybridChunker(tokenizer=tok, merge_peers=True)
    except ImportError:
        return HybridChunker(tokenizer=TOKENIZER_ID, max_tokens=max_tokens, merge_peers=True)


def _pages_of(chunk) -> list[int]:
    pages: set[int] = set()
    for item in getattr(chunk.meta, "doc_items", None) or []:
        for prov in getattr(item, "prov", None) or []:
            if getattr(prov, "page_no", None):
                pages.add(int(prov.page_no))
    return sorted(pages)


def parse_with_docling(path: Path, ocr: bool = True) -> tuple[list[Chunk], int | None]:
    result = _converter(ocr).convert(str(path))
    doc = result.document
    chunker = _chunker()
    chunks: list[Chunk] = []
    for ch in chunker.chunk(dl_doc=doc):
        body = (ch.text or "").strip()
        if not body:
            continue
        headings = getattr(ch.meta, "headings", None) or []
        pages = _pages_of(ch)
        chunks.append(Chunk(
            text=body,
            embed_text=chunker.contextualize(chunk=ch),
            heading=" > ".join(headings)[:1000],
            page_from=pages[0] if pages else None,
            page_to=pages[-1] if pages else None,
        ))
    num_pages = None
    try:
        num_pages = len(doc.pages) or None
    except Exception:  # noqa: BLE001
        pass
    return chunks, num_pages


def _email_text(path: Path) -> tuple[str, str]:
    msg = email.message_from_bytes(path.read_bytes(), policy=email.policy.default)
    header = "\n".join(f"{h}: {msg[h]}" for h in ("From", "To", "Date", "Subject") if msg[h])
    body_part = msg.get_body(preferencelist=("plain", "html"))
    body = body_part.get_content() if body_part else ""
    if body_part is not None and body_part.get_content_subtype() == "html":
        body = html.unescape(re.sub(r"<[^>]+>", " ", body))
    return str(msg["Subject"] or ""), f"{header}\n\n{body}"


def parse_file(path: Path, original_name: str, progress=None) -> tuple[list[Chunk], int | None]:
    """Return (chunks, page_count or None). `progress(text)` is told what is happening."""
    report = progress or (lambda _text: None)
    ext = Path(original_name).suffix.lower()
    if ext in DOCLING_EXTS:
        ocr = ext in IMAGE_EXTS or (ext == ".pdf" and pdf_needs_ocr(path))
        report("reading the document with OCR" if ocr else "reading the document")
        return parse_with_docling(path, ocr=ocr)
    if ext == ".eml":
        subject, body = _email_text(path)
        return split_text(body, heading=subject[:1000]), None
    if ext == ".txt":
        return split_text(path.read_text(encoding="utf-8", errors="replace")), None
    raise ValueError(f"unsupported file type: {ext}")
