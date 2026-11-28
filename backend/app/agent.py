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

from dataclasses import dataclass
from langsmith import traceable

from app.tools.drive_tools import (
    find_existing_study_guide,
    download_pdf_from_drive,
    ensure_study_guides_folder,
    list_study_guides,
    StudyGuideRef,
)
from app.tools.pdf_reader import read_pdf_bytes, PDFReadError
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

    # ── Step 3: Read & Render Slides ──────────────────────────────────────
    try:
        pdf_result = read_pdf_bytes(pdf_bytes=pdf_bytes, filename=filename)
    except PDFReadError as e:
        return GenerateResult(status="error", message=str(e))

    # ── Step 4: Explain Slides (Hierarchical RAG) ─────────────────────────
    try:
        explain_result = await explain_slides(pdf_result)
    except ExplainerError as e:
        return GenerateResult(
            status="error",
            message=f"AI explanation failed: {e}",
        )

    # ── Step 5: Ensure Drive Folder Exists ────────────────────────────────
    try:
        folder_id = await ensure_study_guides_folder(oauth_token=oauth_token)
    except Exception as e:
        return GenerateResult(
            status="error",
            message=f"Could not access/create 'Classroom AI Study Guides' folder: {e}",
        )

    # ── Step 6: Create Google Doc ─────────────────────────────────────────
    try:
        doc_result = await create_study_guide_doc(
            oauth_token=oauth_token,
            folder_id=folder_id,
            source_pdf_id=file_id,
            source_title=pdf_result.pdf_title,
            slides=pdf_result.slides,
            explain_result=explain_result,
        )
    except DocsWriterError as e:
        return GenerateResult(
            status="error",
            message=f"Failed to build Google Doc: {e}",
        )

    return GenerateResult(
        status="created",
        doc_id=doc_result.doc_id,
        doc_url=doc_result.doc_url,
        title=doc_result.title,
        message="Study guide created successfully!",
        slide_count=pdf_result.total_slides,
    )
