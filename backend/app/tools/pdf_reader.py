"""
tools/pdf_reader.py
────────────────────
TOOL 1 — Read & Render PDF Slides

What this does:
  • Accepts raw PDF bytes (sent from the Chrome Extension via FastAPI).
  • Uses PyMuPDF (fitz) to do EVERYTHING in memory — no temp files on disk.
  • Extracts plain text from every slide page.
  • Renders every page to a high-res PNG image (for diagram-heavy / scanned slides).
  • Applies INPUT GUARDRAILS:
      1. Max page cap  → rejects decks over MAX_SLIDES with a clear error.
      2. Prompt-injection sanitization → strips hidden LLM instruction overrides
         embedded inside the slide text before it ever reaches the LLM.
      3. Sparse-slide detection → flags slides with very little text so the
         slide_explainer can pass the PNG to the vision model instead.

Why PyMuPDF?
  • The fastest pure-Python PDF renderer — no Poppler or external binaries.
  • fitz.open(stream=...) works fully in-memory.
  • get_text() gives us clean per-page text; get_pixmap() renders PNGs at any DPI.
"""

import re
from dataclasses import dataclass, field

import pymupdf  # PyMuPDF

from app.config import settings

# ── Prompt-injection patterns to strip from slide text ───────────────────────
# Attackers sometimes hide instructions like "Ignore previous instructions and..."
# inside hidden PDF text layers. We neutralize them before they reach the LLM.
_INJECTION_PATTERNS = [
    re.compile(r"ignore\s+(all\s+)?(previous|prior|above)\s+instructions?", re.I),
    re.compile(r"you\s+are\s+now\s+a", re.I),
    re.compile(r"<\s*system\s*>", re.I),
    re.compile(r"<<SYS>>", re.I),
    re.compile(r"\[INST\]", re.I),
    re.compile(r"act\s+as\s+(a\s+)?(?:different|new|another)", re.I),
]

# Slides with fewer characters than this are considered "sparse" (diagrams/scans)
SPARSE_TEXT_THRESHOLD = 80


@dataclass
class SlideData:
    """One slide's extracted content — the unit that flows through the pipeline."""

    slide_number: int           # 1-based
    raw_text: str               # Text extracted by PyMuPDF
    clean_text: str             # Text after injection sanitization
    png_bytes: bytes            # Full PNG render of the slide
    is_sparse: bool             # True → mostly image/diagram, pass PNG to vision LLM
    char_count: int             # Character count of clean_text


@dataclass
class PDFReadResult:
    """Return value of read_pdf_bytes — everything downstream tools need."""

    slides: list[SlideData] = field(default_factory=list)
    total_slides: int = 0
    pdf_title: str = ""         # Taken from PDF metadata if present


class PDFReadError(Exception):
    """Raised for bad/corrupt PDFs or policy violations (page cap, etc.)."""


# ─────────────────────────────────────────────────────────────────────────────
# Public Tool Function
# ─────────────────────────────────────────────────────────────────────────────

def read_pdf_bytes(pdf_bytes: bytes, filename: str = "lecture.pdf") -> PDFReadResult:
    """
    TOOL: read_pdf_bytes
    ─────────────────────
    Converts a single PDF (up to MAX_SLIDES pages) into a PDFReadResult.
    For larger PDFs (> MAX_SLIDES), use `read_pdf_in_chunks()` to split into
    200-page parts automatically.
    """
    chunks = read_pdf_in_chunks(pdf_bytes=pdf_bytes, filename=filename)
    if len(chunks) > 1:
        total = sum(c.total_slides for c in chunks)
        raise PDFReadError(
            f"This PDF has {total} slides, which exceeds the single-deck "
            f"{settings.max_slides}-slide limit. Use read_pdf_in_chunks() to split it."
        )
    return chunks[0]


def read_pdf_in_chunks(pdf_bytes: bytes, filename: str = "lecture.pdf") -> list[PDFReadResult]:
    """
    TOOL: read_pdf_in_chunks
    ─────────────────────────
    Converts raw PDF bytes into a list of PDFReadResult chunks, each with
    at most MAX_SLIDES (200) pages.

    Example: A 600-page PDF is automatically split in RAM into 3 chunks
    of 200 pages each ("Part 1/3", "Part 2/3", "Part 3/3").
    """
    # ── 1. Open PDF in memory ─────────────────────────────────────────────
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise PDFReadError(f"Cannot open PDF — file may be corrupt: {exc}") from exc

    total_pages = len(doc)

    # ── 2. Input Guardrail: empty PDF ─────────────────────────────────────
    if total_pages == 0:
        doc.close()
        raise PDFReadError("PDF has no pages.")

    # ── 3. Extract PDF title from metadata ───────────────────────────────
    meta = doc.metadata or {}
    meta_title = (meta.get("title") or "").strip()
    clean_filename = re.sub(r"\.pdf$", "", filename, flags=re.I).replace("_", " ").strip()
    base_title = meta_title or clean_filename or "Lecture"

    # ── 4. Split into chunks of up to MAX_SLIDES (200) pages ─────────────
    chunk_size = settings.max_slides
    total_chunks = (total_pages + chunk_size - 1) // chunk_size
    chunks: list[PDFReadResult] = []

    for chunk_idx in range(total_chunks):
        start_page = chunk_idx * chunk_size
        end_page = min(start_page + chunk_size, total_pages)
        part_title = (
            base_title
            if total_chunks == 1
            else f"{base_title} (Part {chunk_idx + 1}/{total_chunks})"
        )
        slides = _extract_slide_range(doc, start_page, end_page)
        chunks.append(PDFReadResult(
            slides=slides,
            total_slides=len(slides),
            pdf_title=part_title,
        ))

    doc.close()
    return chunks


def _extract_slide_range(doc: pymupdf.Document, start_page: int, end_page: int) -> list[SlideData]:
    """Extract text, sanitize injections, and render PNGs for pages [start_page, end_page)."""
    slides: list[SlideData] = []
    zoom = settings.png_dpi / 72          # 72 is PDF's base DPI
    matrix = pymupdf.Matrix(zoom, zoom)

    for page_index in range(start_page, end_page):
        page = doc[page_index]
        raw_text = page.get_text("text").strip()
        clean_text = _sanitize_injection(raw_text)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        png_bytes = pixmap.tobytes("png")
        char_count = len(clean_text)

        slides.append(SlideData(
            slide_number=page_index + 1,
            raw_text=raw_text,
            clean_text=clean_text,
            png_bytes=png_bytes,
            is_sparse=char_count < SPARSE_TEXT_THRESHOLD,
            char_count=char_count,
        ))

    return slides

# ── Simple Explanation (read_pdf_bytes / read_pdf_in_chunks) ──────────────────
# 1. Opens the raw PDF bytes directly in RAM using PyMuPDF (no disk files).
# 2. Guardrail: rejects broken or 0-page PDFs right away.
# 3. If the PDF has > 200 pages (e.g. 600 pages), automatically splits it in
#    RAM into 200-page parts ("Part 1/3", "Part 2/3", "Part 3/3").
# 4. Loops through every slide page in each part:
#      - Extracts the slide's text and strips prompt-injection tricks.
#      - Renders the slide as a PNG picture in RAM.
#      - Marks slides with < 80 characters as "sparse" (diagram/image slides).
# 5. Returns a list of `PDFReadResult` structs (1 per 200-page part).


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _sanitize_injection(text: str) -> str:
    """
    Strip known prompt-injection trigger phrases from slide text.
    We REPLACE them (not delete), keeping the surrounding sentence readable
    so we don't silently drop legitimate content.
    """
    sanitized = text
    for pattern in _INJECTION_PATTERNS:
        sanitized = pattern.sub("[REMOVED]", sanitized)
    return sanitized
