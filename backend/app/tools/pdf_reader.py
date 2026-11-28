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

import io
import re
from dataclasses import dataclass, field

import fitz  # PyMuPDF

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
    Converts raw PDF bytes into a list of SlideData objects.

    Args:
        pdf_bytes: Raw binary content of the PDF file.
        filename:  Original filename (used for the title fallback).

    Returns:
        PDFReadResult with per-slide text, PNG bytes, and flags.

    Raises:
        PDFReadError: If the PDF is corrupt, empty, or exceeds MAX_SLIDES.
    """
    # ── 1. Open PDF in memory ─────────────────────────────────────────────
    try:
        doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        raise PDFReadError(f"Cannot open PDF — file may be corrupt: {exc}") from exc

    total_pages = len(doc)

    # ── 2. Input Guardrail: empty PDF ─────────────────────────────────────
    if total_pages == 0:
        raise PDFReadError("PDF has no pages.")

    # ── 3. Input Guardrail: max page cap ──────────────────────────────────
    if total_pages > settings.max_slides:
        raise PDFReadError(
            f"This PDF has {total_pages} slides, which exceeds the "
            f"{settings.max_slides}-slide limit. "
            f"Please split the deck or use a shorter lecture PDF."
        )

    # ── 4. Extract PDF title from metadata ───────────────────────────────
    meta = doc.metadata or {}
    pdf_title = meta.get("title") or filename.replace(".pdf", "").replace("_", " ").strip()

    # ── 5. Per-slide extraction ───────────────────────────────────────────
    slides: list[SlideData] = []

    # DPI matrix for PNG rendering: higher DPI = sharper images, larger bytes
    zoom = settings.png_dpi / 72          # 72 is PDF's base DPI
    matrix = fitz.Matrix(zoom, zoom)

    for page_index in range(total_pages):
        page = doc[page_index]

        # ── 5a. Extract text ──────────────────────────────────────────────
        raw_text = page.get_text("text").strip()

        # ── 5b. Sanitize prompt injections ───────────────────────────────
        clean_text = _sanitize_injection(raw_text)

        # ── 5c. Render PNG ────────────────────────────────────────────────
        # clip=False → full page; alpha=False → no transparency (smaller file)
        pixmap = page.get_pixmap(matrix=matrix, alpha=False)
        png_bytes = pixmap.tobytes("png")

        # ── 5d. Sparse-slide detection ────────────────────────────────────
        char_count = len(clean_text)
        is_sparse = char_count < SPARSE_TEXT_THRESHOLD

        slides.append(SlideData(
            slide_number=page_index + 1,
            raw_text=raw_text,
            clean_text=clean_text,
            png_bytes=png_bytes,
            is_sparse=is_sparse,
            char_count=char_count,
        ))

    doc.close()

    return PDFReadResult(
        slides=slides,
        total_slides=total_pages,
        pdf_title=pdf_title,
    )

# ── Simple Explanation (read_pdf_bytes) ───────────────────────────────────────
# 1. Opens the raw PDF bytes directly in RAM using PyMuPDF (no disk files).
# 2. Guardrails: rejects broken/empty PDFs and PDFs over 60 slides.
# 3. Loops through every slide page:
#      - Extracts the slide's text and strips prompt-injection tricks.
#      - Renders the slide as a PNG picture in RAM.
#      - Marks slides with < 80 characters as "sparse" (diagram/image slides).
# 4. Returns a `PDFReadResult` struct containing all slides + PDF title.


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
