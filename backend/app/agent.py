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
  • main.py  → when the Chrome Extension hits POST /api/v1/study-guides/generate
  • mcp_server.py → when the MCP server exposes this as a tool

The whole pipeline is wrapped in a LangSmith @traceable span so you can
see every step as a nested trace in the LangSmith UI.
"""

from dataclasses import dataclass, field
from langsmith import traceable

from app.tools.drive_tools import (
    find_existing_study_guide,
    download_pdf_from_drive,
    ensure_study_guides_folder,
    list_study_guides,
    StudyGuideRef,
)
from app.tools.pdf_reader import read_pdf_in_chunks, PDFReadError
from app.tools.slide_explainer import explain_slides, ExplainerError
from app.tools.docs_writer import create_study_guide_doc, DocsWriterError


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
) -> GenerateResult:
    """
    Full end-to-end pipeline: file_id + OAuth token → Google Doc URL.

    Args:
        file_id:      Google Drive file_id of the lecture PDF/Slides.
        oauth_token:  User's Google OAuth Bearer token (from Chrome Extension).

    Returns:
        GenerateResult with status, doc_url, and metadata.
    """

    # ── Step 1: Duplicate Detection ───────────────────────────────────────
    # Always check first — if the guide exists, return immediately.
    # Zero LLM tokens spent, zero processing time.
    existing = await find_existing_study_guide(
        source_pdf_id=file_id,
        oauth_token=oauth_token,
    )
    if existing:
        return GenerateResult(
            status="existing",
            doc_id=existing.doc_id,
            doc_url=existing.doc_url,
            title=existing.title,
            message="Study guide already exists — opening existing doc.",
        )

    # ── Step 2: Download PDF from Drive ───────────────────────────────────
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
    try:
        pdf_chunks = read_pdf_in_chunks(pdf_bytes=pdf_bytes, filename=filename)
    except PDFReadError as e:
        return GenerateResult(status="error", message=str(e))

    # ── Step 4: Ensure Drive Folder Exists ────────────────────────────────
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

    for pdf_chunk in pdf_chunks:
        try:
            explain_result = await explain_slides(pdf_chunk)
        except ExplainerError as e:
            return GenerateResult(
                status="error",
                message=f"AI explanation failed on '{pdf_chunk.pdf_title}': {e}",
            )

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
    return GenerateResult(
        status="created",
        doc_id=first["doc_id"],
        doc_url=first["doc_url"],
        title=first["title"],
        message=msg,
        slide_count=total_slides,
        parts=created_parts,
    )
