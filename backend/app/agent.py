"""
agent.py
─────────
The Orchestrator — connects all 4 tools in the right order.

This is the BRAIN of the backend. It:
  1. Checks for an existing study guide first (duplicate detection).
  2. Downloads the PDF from Drive.
  3. Reads & renders slides using PyMuPDF.
  4. Understands slides using hierarchical RAG + LiteLLM.
  5. Creates the Google Doc with inline images.

It is called by:
  • main.py       → when the Chrome Extension hits /study-guides/generate or /generate-async
  • mcp_server.py → when the MCP server exposes this as a tool

The whole pipeline is wrapped in a LangSmith @traceable span so you can
see every step as a nested trace in the LangSmith UI.
"""

import inspect
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from langsmith import traceable

from app.tools.docs_writer import DocsWriterError, create_study_guide_doc
from app.tools.drive_tools import (
    DriveError,
    StudyGuideRef,
    download_pdf_from_drive,
    ensure_study_guides_folder,
    find_existing_study_guide,
    list_study_guides,
)
from app.tools.pdf_reader import PDFReadError, read_pdf_in_chunks
from app.tools.slide_explainer import ExplainerError, explain_slides

ProgressCallback = Callable[[str, int, int], Awaitable[None] | None]


@dataclass
class GenerateResult:
    """What the FastAPI endpoint returns to the Chrome Extension."""
    status: str         # "existing" | "created" | "error"
    doc_id: str = ""
    doc_url: str = ""
    title: str = ""
    message: str = ""
    slide_count: int = 0
    parts: list[dict] = field(default_factory=list)  # All Docs if split into 200-page parts


# ─────────────────────────────────────────────────────────────────────────────
# Main Orchestrator
# ─────────────────────────────────────────────────────────────────────────────

@traceable(name="generate_study_guide")
async def generate_study_guide(
    file_id: str,
    oauth_token: str,
    on_progress: ProgressCallback | None = None,
) -> GenerateResult:
    """
    Full end-to-end pipeline: file_id + OAuth token → Google Doc URL.

    Args:
        file_id:      Google Drive file_id of the lecture PDF/Slides.
        oauth_token:  User's Google OAuth Bearer token (from Chrome Extension).
        on_progress:  Optional callback(stage_message, completed_pct, total_pct).

    Returns:
        GenerateResult with status, doc_url, and metadata.
    """
    await _emit(on_progress, "Checking for existing study guide...", 5, 100)

    # ── Step 1: Duplicate Detection ───────────────────────────────────────
    # Always check first — if the guide exists, return immediately.
    # Zero LLM tokens spent, zero processing time.
    try:
        existing = await find_existing_study_guide(
            source_pdf_id=file_id,
            oauth_token=oauth_token,
        )
    except DriveError as e:
        return GenerateResult(status="error", message=str(e))

    if existing:
        await _emit(on_progress, "Found existing study guide!", 100, 100)
        return GenerateResult(
            status="existing",
            doc_id=existing.doc_id,
            doc_url=existing.doc_url,
            title=existing.title,
            message="Study guide already exists — opening existing doc.",
        )

    # ── Step 2: Download PDF from Drive ───────────────────────────────────
    await _emit(on_progress, "Downloading slides from Google Drive...", 15, 100)
    try:
        pdf_bytes, filename = await download_pdf_from_drive(
            file_id=file_id,
            oauth_token=oauth_token,
        )
    except Exception as e:
        return GenerateResult(
            status="error",
            message=f"Could not download the PDF from Google Drive: {e}",
        )

    # ── Step 3: Read & Render Slides (auto-splits into 200-page chunks) ───
    await _emit(on_progress, "Reading and rendering slide pages...", 25, 100)
    try:
        pdf_chunks = read_pdf_in_chunks(pdf_bytes=pdf_bytes, filename=filename)
    except PDFReadError as e:
        return GenerateResult(status="error", message=str(e))

    # ── Step 4: Ensure Drive Folder Exists ────────────────────────────────
    await _emit(on_progress, "Preparing Study Guides Drive folder...", 35, 100)
    try:
        folder_id = await ensure_study_guides_folder(oauth_token=oauth_token)
    except Exception as e:
        return GenerateResult(
            status="error",
            message=f"Could not access/create 'Classroom AI Study Guides' folder: {e}",
        )

    # ── Step 5 & 6: Explain + Create 1 Google Doc per 200-page part ───────
    created_parts: list[dict] = []
    total_slides = 0
    num_chunks = len(pdf_chunks)

    for idx, pdf_chunk in enumerate(pdf_chunks):
        chunk_start_pct = 35 + int((idx / num_chunks) * 60)
        chunk_span_pct = max(1, int(60 / num_chunks))

        async def _chunk_progress(msg: str, done: int, total: int) -> None:
            ratio = (done / max(1, total)) * 0.7  # 70% of chunk is LLM explanation
            pct = min(94, chunk_start_pct + int(ratio * chunk_span_pct))
            prefix = f"[Part {idx + 1}/{num_chunks}] " if num_chunks > 1 else ""
            await _emit(on_progress, f"{prefix}{msg}", pct, 100)

        try:
            explain_result = await explain_slides(pdf_chunk, on_progress=_chunk_progress)
        except ExplainerError as e:
            return GenerateResult(
                status="error",
                message=f"AI explanation failed on '{pdf_chunk.pdf_title}': {e}",
            )

        doc_pct = min(97, chunk_start_pct + int(0.8 * chunk_span_pct))
        prefix = f"[Part {idx + 1}/{num_chunks}] " if num_chunks > 1 else ""
        await _emit(on_progress, f"{prefix}Building formatted Google Doc...", doc_pct, 100)

        try:
            doc_result = await create_study_guide_doc(
                oauth_token=oauth_token,
                folder_id=folder_id,
                source_pdf_id=file_id,
                source_title=pdf_chunk.pdf_title,
                slides=pdf_chunk.slides,
                explain_result=explain_result,
            )
        except DocsWriterError as e:
            return GenerateResult(
                status="error",
                message=f"Failed to build Google Doc for '{pdf_chunk.pdf_title}': {e}",
            )

        total_slides += pdf_chunk.total_slides
        created_parts.append({
            "doc_id": doc_result.doc_id,
            "doc_url": doc_result.doc_url,
            "title": doc_result.title,
            "slide_count": pdf_chunk.total_slides,
        })

    first = created_parts[0]
    msg = (
        f"Study guide created in {len(created_parts)} parts!"
        if len(created_parts) > 1
        else "Study guide created successfully!"
    )
    await _emit(on_progress, msg, 100, 100)
    return GenerateResult(
        status="created",
        doc_id=first["doc_id"],
        doc_url=first["doc_url"],
        title=first["title"],
        message=msg,
        slide_count=total_slides,
        parts=created_parts,
    )


async def _emit(
    on_progress: ProgressCallback | None,
    message: str,
    completed: int,
    total: int,
) -> None:
    if on_progress is None:
        return
    res = on_progress(message, completed, total)
    if inspect.isawaitable(res):
        await res
