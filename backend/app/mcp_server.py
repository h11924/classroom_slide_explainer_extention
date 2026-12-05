"""
mcp_server.py
──────────────
FastMCP Server — exposes the agent tools as MCP-callable tools.

This lets you:
  • Test every tool individually using the MCP inspector or any MCP client
    (e.g., Claude Desktop, the agy CLI) BEFORE the Chrome Extension exists.
  • Later, when hosted, the FastAPI server calls the same underlying functions.

Tools exposed:
  1. generate_study_guide   → Full end-to-end pipeline
  2. find_existing_guide    → Duplicate check only (fast path)
  3. list_study_guides      → History panel data
  4. read_pdf_from_url      → Debug: read + render a PDF from a public URL

Run locally:
  uv run mcp dev app/mcp_server.py
"""

import httpx

try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:  # pragma: no cover - fallback for mcp<2
    from mcp.server.fastmcp import FastMCP

from app.agent import generate_study_guide as _generate, GenerateResult
from app.tools.drive_tools import (
    find_existing_study_guide as _find,
    list_study_guides as _list,
)
from app.tools.pdf_reader import PDFReadError, read_pdf_bytes
from app.tools.slide_explainer import ExplainerError, explain_slides

# ── Create MCP server ─────────────────────────────────────────────────────
mcp = FastMCP(
    name="classroom-slide-explainer",
    description="AI-powered lecture PDF → Google Doc study guide generator",
)


# ─────────────────────────────────────────────────────────────────────────────
# MCP Tool 1: Full Pipeline
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def generate_study_guide(file_id: str, oauth_token: str) -> dict:
    """
    Full end-to-end pipeline: Google Drive file_id → Study Guide Google Doc.

    Checks for an existing study guide first. If found, returns the existing
    Doc URL immediately without calling the LLM. If new, runs the full
    PDF reading + AI explanation + Google Doc creation pipeline.

    Args:
        file_id:     Google Drive file ID of the lecture PDF or Google Slides.
        oauth_token: User's Google OAuth Bearer token with drive + docs scopes.

    Returns:
        {
          "status": "existing" | "created" | "error",
          "doc_url": "https://docs.google.com/document/d/<id>/edit",
          "doc_id": "<google-doc-id>",
          "title": "Study Guide — <lecture name>",
          "message": "<human-readable status message>",
          "slide_count": <number>
        }
    """
    result: GenerateResult = await _generate(file_id=file_id, oauth_token=oauth_token)
    return {
        "status": result.status,
        "doc_url": result.doc_url,
        "doc_id": result.doc_id,
        "title": result.title,
        "message": result.message,
        "slide_count": result.slide_count,
        "parts": result.parts,
    }


# ─────────────────────────────────────────────────────────────────────────────
# MCP Tool 2: Duplicate Check Only
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def find_existing_guide(file_id: str, oauth_token: str) -> dict:
    """
    Fast duplicate check: does a study guide exist for this lecture PDF?

    Call this before generate_study_guide to decide whether to show
    "Open Existing Study Guide" or "Explain Slides with AI" in the extension popup.

    Args:
        file_id:     Google Drive file ID of the lecture PDF.
        oauth_token: User's Google OAuth Bearer token.

    Returns:
        {
          "found": true | false,
          "doc_url": "<url if found, else null>",
          "doc_id": "<id if found, else null>",
          "title": "<title if found, else null>"
        }
    """
    result = await _find(source_pdf_id=file_id, oauth_token=oauth_token)
    if result:
        return {
            "found": True,
            "doc_url": result.doc_url,
            "doc_id": result.doc_id,
            "title": result.title,
        }
    return {"found": False, "doc_url": None, "doc_id": None, "title": None}


# ─────────────────────────────────────────────────────────────────────────────
# MCP Tool 3: List Study Guides (History Panel)
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def list_all_study_guides(oauth_token: str, search_query: str = "") -> dict:
    """
    List all study guides created by this app in the user's Google Drive.
    Powers the History Panel in the Chrome Extension popup.

    Args:
        oauth_token:  User's Google OAuth Bearer token.
        search_query: Optional text to filter guides by title.

    Returns:
        {
          "guides": [
            {
              "doc_id": "...",
              "doc_url": "...",
              "title": "Study Guide — Lecture Name",
              "source_pdf_id": "...",
              "created_time": "2024-01-01T12:00:00Z"
            },
            ...
          ],
          "count": <number>
        }
    """
    guides = await _list(oauth_token=oauth_token, search_query=search_query)
    return {
        "guides": [
            {
                "doc_id": g.doc_id,
                "doc_url": g.doc_url,
                "title": g.title,
                "source_pdf_id": g.source_pdf_id,
                "created_time": g.created_time,
            }
            for g in guides
        ],
        "count": len(guides),
    }


# ─────────────────────────────────────────────────────────────────────────────
# MCP Tool 4: Debug — Read & Explain a PDF from a Public URL (no OAuth needed)
# ─────────────────────────────────────────────────────────────────────────────

@mcp.tool()
async def debug_explain_pdf_url(pdf_url: str) -> dict:
    """
    DEBUG TOOL (Phase 1 testing): Download a PDF from a public URL,
    read its slides, and return the AI explanations — no OAuth needed.
    Use this to test the PDF reader + LLM pipeline in isolation
    before wiring up Google Drive authentication.

    Args:
        pdf_url: Publicly accessible URL of a PDF file.

    Returns:
        {
          "total_slides": <number>,
          "pdf_title": "<title>",
          "deck_overview": { "course_topic": "...", "section_map": {}, "key_narrative": "..." },
          "slide_explanations": [ { "slide_number": 1, "plain_explanation": "...", ... }, ... ],
          "master_summary": { "big_picture": "...", "exam_takeaways": [...] }
        }
    """
    # Download PDF bytes
    try:
        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            resp = await client.get(pdf_url)
            if not resp.is_success:
                return {"error": f"Could not download PDF: HTTP {resp.status_code}"}
            pdf_bytes = resp.content
    except httpx.HTTPError as exc:
        return {"error": f"Could not download PDF: {exc}"}

    # Read slides
    try:
        pdf_result = read_pdf_bytes(pdf_bytes=pdf_bytes, filename="debug.pdf")
        explain_result = await explain_slides(pdf_result)
    except (PDFReadError, ExplainerError) as exc:
        return {"error": str(exc)}

    # Return structured output (omit PNG bytes — too large for MCP response)
    return {
        "total_slides": pdf_result.total_slides,
        "pdf_title": pdf_result.pdf_title,
        "deck_overview": {
            "course_topic": explain_result.deck_overview.course_topic,
            "section_map": explain_result.deck_overview.section_map,
            "key_narrative": explain_result.deck_overview.key_narrative,
        },
        "slide_explanations": [
            {
                "slide_number": e.slide_number,
                "plain_explanation": e.plain_explanation,
                "real_world_analogy": e.real_world_analogy,
                "key_terms_formulas": e.key_terms_formulas,
            }
            for e in explain_result.slide_explanations
        ],
        "master_summary": {
            "big_picture": explain_result.master_summary.big_picture,
            "exam_takeaways": explain_result.master_summary.exam_takeaways,
        },
    }


# ─────────────────────────────────────────────────────────────────────────────
# Entry point for standalone MCP dev mode
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    mcp.run()
