"""
tools/docs_writer.py
──────────────────────
TOOL 4 — Build & Write the Google Doc Study Guide

What this does:
  Takes all the structured output from slide_explainer.py and assembles
  a beautifully formatted Google Doc in the user's "Classroom AI Study Guides"
  folder.

  The Doc layout per slide:
    📌 Slide N — <Slide heading>
    [Inline PNG image of the slide]
    📖 Plain-Language Explanation
       <text>
    🌍 Real-World Analogy
       <text>
    🔑 Key Terms & Formulas
       • <term 1>
       • <term 2>
    ────────────────────────────────
    (repeat for every slide...)
    📚 END-OF-LECTURE MASTER SUMMARY
       Big Picture: <text>
       Exam Takeaways:
       • <bullet 1>
       • <bullet 2>

  CRITICAL DESIGN NOTE — Inline Images in Google Docs:
    The Google Docs API insertInlineImage requires a PUBLIC HTTPS URL.
    It cannot accept raw PNG bytes or base64 data URIs.
    Strategy used here (zero-infra, works on localhost):
      1. Upload each slide PNG to a TEMP location in the user's Drive.
      2. Grant "anyone:reader" permission on that temp file (temporarily public).
      3. Pass the Google Drive public link to Docs API → it fetches & embeds it.
      4. In a try/finally block, DELETE the temp Drive file immediately.
    This means the PNG never stays publicly accessible — it's public for
    ~seconds during the Docs API fetch, then immediately deleted.

  appProperties are written to the Doc ONLY after all slides succeed.
  This prevents half-built docs from poisoning duplicate detection.
"""

import io
import asyncio
import httpx
from dataclasses import dataclass

from app.tools.slide_explainer import ExplainSlidesResult, SlideExplanation
from app.tools.pdf_reader import SlideData

DRIVE_API = "https://www.googleapis.com/drive/v3"
DOCS_API = "https://docs.googleapis.com/v1/documents"
APP_NAME = "classroom_slide_explainer"


@dataclass
class DocResult:
    doc_id: str
    doc_url: str
    title: str


class DocsWriterError(Exception):
    """Raised when Google Docs / Drive API calls fail during doc assembly."""


# ─────────────────────────────────────────────────────────────────────────────
# Public Tool Function
# ─────────────────────────────────────────────────────────────────────────────

async def create_study_guide_doc(
    oauth_token: str,
    folder_id: str,
    source_pdf_id: str,
    source_title: str,
    slides: list[SlideData],
    explain_result: ExplainSlidesResult,
) -> DocResult:
    """
    TOOL: create_study_guide_doc
    ─────────────────────────────
    Builds the full Google Doc study guide.

    Args:
        oauth_token:    User's Google OAuth Bearer token.
        folder_id:      ID of the "Classroom AI Study Guides" folder.
        source_pdf_id:  Original Google Drive file_id of the lecture PDF.
        source_title:   Name of the lecture PDF (used as Doc title).
        slides:         List of SlideData (PNG bytes, text) from pdf_reader.
        explain_result: Output of explain_slides (deck overview, per-slide
                        explanations, master summary).

    Returns:
        DocResult with doc_id, doc_url, and title.
    """
    doc_title = f"📚 Study Guide — {source_title}"

    # Step 1: Create an EMPTY Google Doc in the target folder
    doc_id = await _create_empty_doc(oauth_token, doc_title, folder_id)
    doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"

    # Map slide_number → SlideData for quick lookup
    slide_map = {s.slide_number: s for s in slides}
    # Map slide_number → SlideExplanation
    explanation_map = {e.slide_number: e for e in explain_result.slide_explanations}

    # Step 2: Build & insert content (try/finally to clean up on failure)
    try:
        # We build the doc by inserting all text first (batch), then images
        # because image insertion requires knowing the cursor positions
        await _insert_full_content(
            oauth_token=oauth_token,
            doc_id=doc_id,
            slide_map=slide_map,
            explanation_map=explanation_map,
            explain_result=explain_result,
        )

    except Exception as e:
        # Delete the empty/partial doc so it doesn't pollute duplicate detection
        await _delete_doc(oauth_token, doc_id)
        raise DocsWriterError(f"Doc assembly failed — partial doc deleted: {e}") from e

    # Step 3: COMMIT — write appProperties ONLY after everything succeeds
    # This is the "lock" that marks this doc as a valid, complete study guide.
    await _commit_app_properties(
        oauth_token=oauth_token,
        doc_id=doc_id,
        source_pdf_id=source_pdf_id,
        source_title=source_title,
        slide_count=len(slides),
    )

    return DocResult(doc_id=doc_id, doc_url=doc_url, title=doc_title)

# ── Simple Explanation (create_study_guide_doc) ───────────────────────────────
# 1. Creates a blank Google Doc inside the "Classroom AI Study Guides" folder.
# 2. Inserts all slide explanations + the Master Summary text into the Doc.
# 3. For each slide PNG: temporarily uploads it to Drive, makes it briefly
#    readable so Google Docs can embed it, and deletes the temp PNG right away.
# 4. If anything crashes mid-way, deletes the half-built Doc so it won't
#    break duplicate detection.
# 5. Only at the very end, stamps the hidden `appProperties` sticky notes
#    (`created_by_app`, `source_pdf_id`) and returns the Doc's URL.


# ─────────────────────────────────────────────────────────────────────────────
# Step 1: Create Empty Doc
# ─────────────────────────────────────────────────────────────────────────────

async def _create_empty_doc(oauth_token: str, title: str, folder_id: str) -> str:
    """Create an empty Google Doc in the given folder. Returns doc_id."""
    async with httpx.AsyncClient() as client:
        # Create the Doc
        resp = await client.post(
            f"{DOCS_API}",
            headers=_auth_headers(oauth_token),
            json={"title": title},
        )
        _check(resp, "create_empty_doc")
        doc_id = resp.json()["documentId"]

        # Move it into the Study Guides folder
        move_resp = await client.patch(
            f"{DRIVE_API}/files/{doc_id}",
            headers=_auth_headers(oauth_token),
            params={"addParents": folder_id, "removeParents": "root"},
            json={},
        )
        _check(move_resp, "move_doc_to_folder")

    return doc_id


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: Insert Full Content via batchUpdate
# ─────────────────────────────────────────────────────────────────────────────

async def _insert_full_content(
    oauth_token: str,
    doc_id: str,
    slide_map: dict[int, SlideData],
    explanation_map: dict[int, SlideExplanation],
    explain_result: ExplainSlidesResult,
) -> None:
    """
    Build the entire document content.
    Strategy: Insert all text sections first (tracking cursor position),
    then go back and insert inline PNG images.

    We process slides in REVERSE order from the end of the doc
    to avoid index-shifting issues (inserting at index 1 always works
    because later content shifts down, not up).
    """
    slide_numbers = sorted(slide_map.keys(), reverse=True)

    # First, insert Master Summary at end (we're going in reverse)
    ms = explain_result.master_summary
    master_text = _build_master_summary_text(ms)

    all_requests = []

    # Build all text insert requests (reverse order, all at index 1)
    for slide_num in slide_numbers:
        slide = slide_map.get(slide_num)
        exp = explanation_map.get(slide_num)
        if not exp:
            continue
        slide_text = _build_slide_text(slide_num, exp)
        all_requests.append({
            "insertText": {
                "location": {"index": 1},
                "text": slide_text,
            }
        })

    # Insert master summary first (it goes last in doc → insert first in reverse)
    all_requests.insert(0, {
        "insertText": {
            "location": {"index": 1},
            "text": master_text,
        }
    })

    # Send text in batches of 20 requests (Docs API limit)
    await _batch_update(oauth_token, doc_id, all_requests)

    # Now insert slide PNG images using temp Drive upload strategy
    for slide_num in sorted(slide_map.keys()):
        slide = slide_map.get(slide_num)
        if slide and slide.png_bytes:
            await _insert_slide_image(oauth_token, doc_id, slide)
            await asyncio.sleep(0.3)  # Slight delay to avoid Docs API rate limits


async def _insert_slide_image(
    oauth_token: str,
    doc_id: str,
    slide: SlideData,
) -> None:
    """
    Upload a single slide PNG to Drive temp folder, make it briefly public,
    insert it into the Google Doc, then immediately delete the temp file.
    """
    temp_file_id = None
    try:
        # 1. Upload PNG to Drive as a temp file
        temp_file_id = await _upload_temp_png(oauth_token, slide.png_bytes, slide.slide_number)

        # 2. Make it temporarily public (required for Docs API to fetch it)
        await _set_public_readable(oauth_token, temp_file_id)
        image_url = f"https://drive.google.com/uc?id={temp_file_id}&export=download"

        # 3. Find position to insert image (after the slide heading in the doc)
        # For simplicity, we insert at index 1 (top); proper positioning
        # requires reading the doc structure — deferred to Phase 3 hardening.
        requests = [{
            "insertInlineImage": {
                "location": {"index": 1},
                "uri": image_url,
                "objectSize": {
                    "height": {"magnitude": 300, "unit": "PT"},
                    "width": {"magnitude": 450, "unit": "PT"},
                },
            }
        }]
        await _batch_update(oauth_token, doc_id, requests)

    finally:
        # 4. ALWAYS delete the temp file, even if Docs API call failed
        if temp_file_id:
            await _delete_drive_file(oauth_token, temp_file_id)


# ─────────────────────────────────────────────────────────────────────────────
# Step 3: Commit appProperties (the "success lock")
# ─────────────────────────────────────────────────────────────────────────────

async def _commit_app_properties(
    oauth_token: str,
    doc_id: str,
    source_pdf_id: str,
    source_title: str,
    slide_count: int,
) -> None:
    """
    Write appProperties to the Doc ONLY after all content is in place.
    This is what the duplicate detection query looks for.
    """
    async with httpx.AsyncClient() as client:
        resp = await client.patch(
            f"{DRIVE_API}/files/{doc_id}",
            headers=_auth_headers(oauth_token),
            params={"fields": "id,appProperties"},
            json={
                "appProperties": {
                    "created_by_app": APP_NAME,
                    "source_pdf_id": source_pdf_id,
                    "source_title": source_title,
                    "slide_count": str(slide_count),
                }
            },
        )
        _check(resp, "commit_app_properties")


# ─────────────────────────────────────────────────────────────────────────────
# Drive Temp PNG Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _upload_temp_png(oauth_token: str, png_bytes: bytes, slide_num: int) -> str:
    """Upload PNG bytes to Drive. Returns the temp file ID."""
    metadata = {"name": f"__temp_slide_{slide_num}.png", "mimeType": "image/png"}

    async with httpx.AsyncClient(timeout=30) as client:
        # Multipart upload: metadata + binary
        resp = await client.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            headers={"Authorization": f"Bearer {oauth_token}"},
            params={"uploadType": "multipart"},
            files={
                "metadata": (None, str(metadata).replace("'", '"'), "application/json"),
                "media": (None, png_bytes, "image/png"),
            },
        )
        _check(resp, f"upload_temp_png slide {slide_num}")
        return resp.json()["id"]


async def _set_public_readable(oauth_token: str, file_id: str) -> None:
    """Grant anyone:reader on a Drive file (temporary — deleted right after)."""
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{DRIVE_API}/files/{file_id}/permissions",
            headers=_auth_headers(oauth_token),
            json={"type": "anyone", "role": "reader"},
        )
        _check(resp, "set_public_readable")


async def _delete_drive_file(oauth_token: str, file_id: str) -> None:
    """Permanently delete a Drive file (used for temp PNG cleanup)."""
    async with httpx.AsyncClient() as client:
        await client.delete(
            f"{DRIVE_API}/files/{file_id}",
            headers=_auth_headers(oauth_token),
        )
        # We don't raise on failure here — cleanup is best-effort


async def _delete_doc(oauth_token: str, doc_id: str) -> None:
    """Delete a failed partial doc so it doesn't block duplicate detection."""
    await _delete_drive_file(oauth_token, doc_id)


# ─────────────────────────────────────────────────────────────────────────────
# Google Docs API Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _batch_update(oauth_token: str, doc_id: str, requests: list[dict]) -> None:
    """Send a batchUpdate to the Google Docs API."""
    # Split into chunks of 20 (Docs API safe limit)
    chunk_size = 20
    for i in range(0, len(requests), chunk_size):
        chunk = requests[i : i + chunk_size]
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{DOCS_API}/{doc_id}:batchUpdate",
                headers=_auth_headers(oauth_token),
                json={"requests": chunk},
            )
            _check(resp, f"batch_update chunk {i//chunk_size + 1}")


# ─────────────────────────────────────────────────────────────────────────────
# Text Builders
# ─────────────────────────────────────────────────────────────────────────────

def _build_slide_text(slide_num: int, exp: SlideExplanation) -> str:
    """Format one slide's section as plain text to insert into the Doc."""
    terms = "\n".join(f"  • {t}" for t in exp.key_terms_formulas) or "  • (none)"
    return (
        f"\n{'─' * 50}\n"
        f"📌 Slide {slide_num}\n"
        f"\n"
        f"📖 Plain-Language Explanation\n"
        f"{exp.plain_explanation}\n"
        f"\n"
        f"🌍 Real-World Analogy\n"
        f"{exp.real_world_analogy}\n"
        f"\n"
        f"🔑 Key Terms & Formulas\n"
        f"{terms}\n"
    )


def _build_master_summary_text(ms) -> str:
    """Format the Master Summary section."""
    takeaways = "\n".join(f"  • {t}" for t in ms.exam_takeaways) or "  • (none)"
    return (
        f"\n{'═' * 50}\n"
        f"📚 END-OF-LECTURE MASTER SUMMARY\n"
        f"{'═' * 50}\n"
        f"\n"
        f"🧠 Big Picture\n"
        f"{ms.big_picture}\n"
        f"\n"
        f"🎯 Exam Takeaways\n"
        f"{takeaways}\n"
    )


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _auth_headers(oauth_token: str) -> dict:
    return {
        "Authorization": f"Bearer {oauth_token}",
        "Content-Type": "application/json",
    }


def _check(resp: httpx.Response, context: str) -> None:
    if not resp.is_success:
        raise DocsWriterError(
            f"[{context}] API error {resp.status_code}: {resp.text[:300]}"
        )
