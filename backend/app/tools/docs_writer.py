"""
tools/docs_writer.py
──────────────────────
TOOL 4 — Build & Write the Google Doc Study Guide

What this does:
  Takes all the structured output from slide_explainer.py and assembles
  a beautifully formatted Google Doc in the user's "Classroom AI Study Guides"
  folder.

  The Doc layout per slide:
    📚 Study Guide — <Lecture Title>
    Deck Overview (Topic, Big Picture, Section Map)
    ────────────────────────────────
    📌 Slide N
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

import asyncio
import json
import re
from dataclasses import dataclass

import httpx

from app.tools.pdf_reader import SlideData
from app.tools.slide_explainer import DeckOverview, ExplainSlidesResult, SlideExplanation

DRIVE_API = "https://www.googleapis.com/drive/v3"
DOCS_API = "https://docs.googleapis.com/v1/documents"
APP_NAME = "classroom_slide_explainer"

_SLIDE_HEADING_RE = re.compile(r"^📌 Slide (\d+)\s*$")
_BOLD_LABELS = (
    "Course Topic:",
    "Lecture Narrative:",
    "Section Map:",
    "📖 Plain-Language Explanation",
    "🌍 Real-World Analogy",
    "🔑 Key Terms & Formulas",
    "🧠 Big Picture",
    "🎯 Exam Takeaways",
)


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

    # Step 1: Create an EMPTY Google Doc directly in the target folder
    doc_id = await _create_empty_doc(oauth_token, doc_title, folder_id)
    doc_url = f"https://docs.google.com/document/d/{doc_id}/edit"

    slide_map = {s.slide_number: s for s in slides}
    explanation_map = {e.slide_number: e for e in explain_result.slide_explanations}

    # Step 2: Build & insert content (clean up partial doc on failure)
    try:
        await _insert_full_content(
            oauth_token=oauth_token,
            doc_id=doc_id,
            doc_title=doc_title,
            slide_map=slide_map,
            explanation_map=explanation_map,
            explain_result=explain_result,
        )
    except Exception as e:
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
# 2. Inserts the Deck Overview, all slide explanations, and the Master Summary.
# 3. Reads back paragraph positions, applies clean heading/bold styling, and
#    inserts each slide PNG right beneath its own "📌 Slide N" heading
#    (processing from bottom to top so earlier indices never shift).
# 4. If anything crashes mid-way, deletes the half-built Doc so it won't
#    break duplicate detection.
# 5. Only at the very end, stamps the hidden `appProperties` sticky notes
#    (`created_by_app`, `source_pdf_id`) and returns the Doc's URL.


# ─────────────────────────────────────────────────────────────────────────────
# Step 1: Create Empty Doc in Target Folder
# ─────────────────────────────────────────────────────────────────────────────

async def _create_empty_doc(oauth_token: str, title: str, folder_id: str) -> str:
    """Create an empty Google Doc inside `folder_id`. Returns doc_id."""
    payload: dict = {
        "name": title,
        "mimeType": "application/vnd.google-apps.document",
    }
    if folder_id:
        payload["parents"] = [folder_id]

    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{DRIVE_API}/files",
            headers=_auth_headers(oauth_token),
            params={"fields": "id"},
            json=payload,
        )
        _check(resp, "create_empty_doc")
        return resp.json()["id"]


# ─────────────────────────────────────────────────────────────────────────────
# Step 2: Insert Full Content, Style Headings, & Embed Inline Slide Images
# ─────────────────────────────────────────────────────────────────────────────

async def _insert_full_content(
    oauth_token: str,
    doc_id: str,
    doc_title: str,
    slide_map: dict[int, SlideData],
    explanation_map: dict[int, SlideExplanation],
    explain_result: ExplainSlidesResult,
) -> None:
    """
    Build the entire document content:
      1. Insert all text (header + deck overview + slides 1..N + master summary)
         in reverse order at index 1.
      2. Fetch document structure once to get exact UTF-16 paragraph indices.
      3. Apply Heading 1 / Heading 2 / bold styles.
      4. Insert slide PNG images in DESCENDING slide order right after each
         `📌 Slide N` heading so earlier character indices never shift.
    """
    slide_numbers = sorted(slide_map.keys(), reverse=True)
    all_requests: list[dict] = []

    # Reverse order at index 1: Master Summary goes last in doc → inserted first
    if explain_result.master_summary is not None:
        master_text = _build_master_summary_text(explain_result.master_summary)
        all_requests.append({
            "insertText": {"location": {"index": 1}, "text": master_text}
        })

    for slide_num in slide_numbers:
        exp = explanation_map.get(slide_num)
        if not exp:
            continue
        slide_text = _build_slide_text(slide_num, exp)
        all_requests.append({
            "insertText": {"location": {"index": 1}, "text": slide_text}
        })

    # Overview + document title go at the top → inserted last at index 1
    overview_text = _build_overview_text(doc_title, explain_result.deck_overview)
    all_requests.append({
        "insertText": {"location": {"index": 1}, "text": overview_text}
    })

    await _batch_update(oauth_token, doc_id, all_requests)

    # Read document structure to locate heading positions & apply formatting
    doc_json = await _get_document(oauth_token, doc_id)
    slide_insert_indices, style_requests = _analyze_document_layout(doc_json)

    if style_requests:
        await _batch_update(oauth_token, doc_id, style_requests)

    # Insert slide PNGs in DESCENDING slide order so indices above stay valid
    for slide_num in sorted(slide_map.keys(), reverse=True):
        slide = slide_map.get(slide_num)
        insert_idx = slide_insert_indices.get(slide_num)
        if slide and slide.png_bytes and insert_idx is not None:
            await _insert_slide_image(oauth_token, doc_id, slide, insert_idx)
            await asyncio.sleep(0.25)  # Gentle pacing for Docs API rate limits


async def _get_document(oauth_token: str, doc_id: str) -> dict:
    """Fetch full Google Doc JSON to inspect paragraph start/end indices."""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.get(
            f"{DOCS_API}/{doc_id}",
            headers=_auth_headers(oauth_token),
        )
        _check(resp, "get_document")
        return resp.json()


def _analyze_document_layout(doc_json: dict) -> tuple[dict[int, int], list[dict]]:
    """
    Scan document body paragraphs to find:
      • `slide_insert_indices`: {slide_number: index right after `📌 Slide N\\n`}
      • `style_requests`: Docs API formatting requests (Headings + Bold labels)
    """
    slide_insert_indices: dict[int, int] = {}
    style_requests: list[dict] = []

    body_content = doc_json.get("body", {}).get("content", [])
    for elem in body_content:
        para = elem.get("paragraph")
        if not para:
            continue

        start_idx = elem.get("startIndex")
        end_idx = elem.get("endIndex")
        if start_idx is None or end_idx is None or end_idx <= start_idx:
            continue

        text = "".join(
            run.get("textRun", {}).get("content", "")
            for run in para.get("elements", [])
        )
        stripped = text.strip()
        if not stripped:
            continue

        # Title paragraph → HEADING_1
        if stripped.startswith("📚 Study Guide —"):
            style_requests.append(_paragraph_style_req(start_idx, end_idx, "HEADING_1"))
            continue

        # Slide heading → HEADING_2 + record image insertion index right after it
        slide_match = _SLIDE_HEADING_RE.match(stripped)
        if slide_match:
            slide_num = int(slide_match.group(1))
            slide_insert_indices[slide_num] = end_idx
            style_requests.append(_paragraph_style_req(start_idx, end_idx, "HEADING_2"))
            continue

        # Master Summary heading → HEADING_2
        if stripped == "📚 END-OF-LECTURE MASTER SUMMARY":
            style_requests.append(_paragraph_style_req(start_idx, end_idx, "HEADING_2"))
            continue

        # Bold sub-section labels
        for label in _BOLD_LABELS:
            if stripped.startswith(label):
                label_offset = text.find(label)
                bold_start = start_idx + label_offset
                bold_end = bold_start + len(label)
                style_requests.append({
                    "updateTextStyle": {
                        "range": {"startIndex": bold_start, "endIndex": bold_end},
                        "textStyle": {"bold": True},
                        "fields": "bold",
                    }
                })
                break

    return slide_insert_indices, style_requests


def _paragraph_style_req(start_idx: int, end_idx: int, named_style: str) -> dict:
    return {
        "updateParagraphStyle": {
            "range": {"startIndex": start_idx, "endIndex": end_idx},
            "paragraphStyle": {"namedStyleType": named_style},
            "fields": "namedStyleType",
        }
    }


async def _insert_slide_image(
    oauth_token: str,
    doc_id: str,
    slide: SlideData,
    insert_index: int,
) -> None:
    """
    Upload a single slide PNG to Drive temp folder, make it briefly public,
    insert it into the Google Doc at `insert_index`, then immediately delete the temp file.
    """
    temp_file_id = None
    try:
        temp_file_id = await _upload_temp_png(oauth_token, slide.png_bytes, slide.slide_number)
        await _set_public_readable(oauth_token, temp_file_id)
        image_url = f"https://drive.google.com/uc?id={temp_file_id}&export=download"

        requests = [
            {
                "insertText": {
                    "location": {"index": insert_index},
                    "text": "\n",
                }
            },
            {
                "insertInlineImage": {
                    "location": {"index": insert_index},
                    "uri": image_url,
                    "objectSize": {
                        "height": {"magnitude": 270, "unit": "PT"},
                        "width": {"magnitude": 430, "unit": "PT"},
                    },
                }
            },
        ]
        await _batch_update(oauth_token, doc_id, requests)

    finally:
        # ALWAYS delete the temp file, even if Docs API call failed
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
    async with httpx.AsyncClient(timeout=30) as client:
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
        resp = await client.post(
            "https://www.googleapis.com/upload/drive/v3/files",
            headers={"Authorization": f"Bearer {oauth_token}"},
            params={"uploadType": "multipart"},
            files={
                "metadata": (None, json.dumps(metadata), "application/json"),
                "media": (None, png_bytes, "image/png"),
            },
        )
        _check(resp, f"upload_temp_png slide {slide_num}")
        return resp.json()["id"]


async def _set_public_readable(oauth_token: str, file_id: str) -> None:
    """Grant anyone:reader on a Drive file (temporary — deleted right after)."""
    async with httpx.AsyncClient(timeout=30) as client:
        resp = await client.post(
            f"{DRIVE_API}/files/{file_id}/permissions",
            headers=_auth_headers(oauth_token),
            json={"type": "anyone", "role": "reader"},
        )
        _check(resp, "set_public_readable")


async def _delete_drive_file(oauth_token: str, file_id: str) -> None:
    """Permanently delete a Drive file (used for temp PNG cleanup)."""
    async with httpx.AsyncClient(timeout=30) as client:
        await client.delete(
            f"{DRIVE_API}/files/{file_id}",
            headers=_auth_headers(oauth_token),
        )


async def _delete_doc(oauth_token: str, doc_id: str) -> None:
    """Delete a failed partial doc so it doesn't block duplicate detection."""
    await _delete_drive_file(oauth_token, doc_id)


# ─────────────────────────────────────────────────────────────────────────────
# Google Docs API Helpers
# ─────────────────────────────────────────────────────────────────────────────

async def _batch_update(oauth_token: str, doc_id: str, requests: list[dict]) -> None:
    """Send a batchUpdate to the Google Docs API."""
    chunk_size = 20
    for i in range(0, len(requests), chunk_size):
        chunk = requests[i : i + chunk_size]
        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.post(
                f"{DOCS_API}/{doc_id}:batchUpdate",
                headers=_auth_headers(oauth_token),
                json={"requests": chunk},
            )
            _check(resp, f"batch_update chunk {i // chunk_size + 1}")


# ─────────────────────────────────────────────────────────────────────────────
# Text Builders
# ─────────────────────────────────────────────────────────────────────────────

def _build_overview_text(doc_title: str, overview: DeckOverview | None) -> str:
    """Format the top-of-doc title and lecture overview section."""
    if overview is None:
        return f"{doc_title}\n\n"

    sections_lines = "\n".join(
        f"  • {k}: {v}" for k, v in (overview.section_map or {}).items()
    )
    sections_block = f"Section Map:\n{sections_lines}\n" if sections_lines else ""

    return (
        f"{doc_title}\n\n"
        f"Course Topic: {overview.course_topic}\n"
        f"Lecture Narrative: {overview.key_narrative}\n"
        f"{sections_block}"
    )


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
