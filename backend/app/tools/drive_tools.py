"""
tools/drive_tools.py
──────────────────────
TOOL 3 — Google Drive Operations

What this does:
  Wraps the Google Drive REST API for everything the agent needs:

  find_existing_study_guide(source_pdf_id, oauth_token)
    → Queries Drive appProperties to check if we already generated a
      study guide for this exact PDF. If yes, returns the existing Doc URL
      so we NEVER waste tokens regenerating.

  list_study_guides(oauth_token, search_query)
    → Powers the Chrome Extension's History Panel. Returns all Docs tagged
      with created_by_app="classroom_slide_explainer", sorted newest-first.

  download_pdf_from_drive(file_id, oauth_token)
    → Downloads the source PDF bytes from Drive. Handles two cases:
        • Native Google Slides → auto-exports to PDF via Drive export endpoint.
        • Regular PDF / .pptx → downloads as-is via alt=media.

  ensure_study_guides_folder(oauth_token)
    → Finds OR creates the "Classroom AI Study Guides" folder in Drive root.
      Returns the folder ID. Idempotent — safe to call every time.

Why Google Drive appProperties?
  • appProperties are hidden key-value pairs attached to any Drive file.
  • They are PRIVATE to the Google Cloud project that wrote them — users
    can't accidentally see or delete them from Drive UI.
  • This gives us duplicate detection + history without any database!
  • Query syntax: appProperties has { key='X' and value='Y' }

  import httpx makes python send  web request
  
"""

import httpx
from dataclasses import dataclass

APP_NAME = "classroom_slide_explainer"
FOLDER_NAME = "Classroom AI Study Guides"
DRIVE_API = "https://www.googleapis.com/drive/v3"
UPLOAD_API = "https://www.googleapis.com/upload/drive/v3"


@dataclass
class StudyGuideRef:
    """Minimal reference to an already-generated study guide Doc."""
    doc_id: str
    doc_url: str
    title: str
    source_pdf_id: str
    created_time: str


class DriveError(Exception):
    """Raised when a Drive API call fails."""


# ─────────────────────────────────────────────────────────────────────────────
# Tool: find_existing_study_guide
# ─────────────────────────────────────────────────────────────────────────────

async def find_existing_study_guide(
    source_pdf_id: str,
    oauth_token: str,
) -> StudyGuideRef | None:
    """
    TOOL: find_existing_study_guide
    ────────────────────────────────
    Query Drive appProperties to check if a study guide already exists
    for this PDF. Returns a StudyGuideRef if found, None if not.

    This is ALWAYS the first call in the pipeline — if it returns a result,
    we skip the entire LLM pipeline and return the existing Doc immediately.
    """
    # Drive API query using appProperties filter
    safe_pdf_id = _escape_query_value(source_pdf_id)
    query = (
        f"appProperties has {{ key='created_by_app' and value='{APP_NAME}' }} "
        f"and appProperties has {{ key='source_pdf_id' and value='{safe_pdf_id}' }} "
        f"and trashed=false"
    )

    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{DRIVE_API}/files",
            headers=_auth_headers(oauth_token),
            params={
                "q": query,
                "fields": "files(id,name,webViewLink,appProperties,createdTime)",
                "orderBy": "createdTime desc",
                "pageSize": 1,
            },
        )
        _check_response(resp, "find_existing_study_guide")

    files = resp.json().get("files", [])
    if not files:
        return None

    f = files[0]
    return StudyGuideRef(
        doc_id=f["id"],
        doc_url=f.get("webViewLink", f"https://docs.google.com/document/d/{f['id']}/edit"),
        title=f.get("name", "Study Guide"),
        source_pdf_id=f.get("appProperties", {}).get("source_pdf_id", source_pdf_id),
        created_time=f.get("createdTime", ""),
    )

# ── Simple Explanation (find_existing_study_guide) ────────────────────────────
# 1. Takes the PDF's ID and the user's Google login token (oauth_token).
# 2. Builds a Drive search rule: find a non-trashed file with our hidden
#    sticky notes (created_by_app + source_pdf_id == this PDF).
# 3. Opens a temporary web client (`httpx.AsyncClient`) and sends a GET
#    request to Google Drive's /files API with our token + search rule.
# 4. `_check_response` stops right away if Google returns an error.
# 5. If Google finds a matching Study Guide Doc, packs its ID, link, and title
#    into a `StudyGuideRef` struct and returns it (so we skip calling the AI!).
# 6. If nothing is found, returns `None`.


# ─────────────────────────────────────────────────────────────────────────────
# Tool: list_study_guides
# ─────────────────────────────────────────────────────────────────────────────

async def list_study_guides(
    oauth_token: str,
    search_query: str = "",
) -> list[StudyGuideRef]:
    """
    TOOL: list_study_guides
    ────────────────────────
    Returns all study guides this app has created in the user's Drive,
    sorted newest-first. Powers the Chrome Extension's History Panel.

    Args:
        oauth_token:  User's Google OAuth Bearer token.
        search_query: Optional title filter (applied client-side after fetching).
    """
    query = (
        f"appProperties has {{ key='created_by_app' and value='{APP_NAME}' }} "
        f"and trashed=false"
    )

    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{DRIVE_API}/files",
            headers=_auth_headers(oauth_token),
            params={
                "q": query,
                "fields": "files(id,name,webViewLink,appProperties,createdTime,modifiedTime)",
                "orderBy": "modifiedTime desc",
                "pageSize": 100,
            },
        )
        _check_response(resp, "list_study_guides")

    files = resp.json().get("files", [])

    guides = [
        StudyGuideRef(
            doc_id=f["id"],
            doc_url=f.get("webViewLink", f"https://docs.google.com/document/d/{f['id']}/edit"),
            title=f.get("name", "Study Guide"),
            source_pdf_id=f.get("appProperties", {}).get("source_pdf_id", ""),
            created_time=f.get("createdTime", ""),
        )
        for f in files
    ]

    # Optional client-side title filter for History Panel search bar
    if search_query:
        q = search_query.lower()
        guides = [g for g in guides if q in g.title.lower()]

    return guides

# ── Simple Explanation (list_study_guides) ────────────────────────────────────
# 1. Used ONLY for the Chrome Extension's History Panel (not the AI pipeline).
# 2. Sends a Drive search (`query`) asking for ALL non-trashed files that have
#    our app's sticky note (`created_by_app == classroom_slide_explainer`),
#    newest first (up to 100 files).
# 3. Converts each file from Google's reply into a `StudyGuideRef` struct.
# 4. If the user typed something in the search bar (`search_query`), filters
#    the list in Python to keep only matching titles; otherwise returns all.


# ─────────────────────────────────────────────────────────────────────────────
# Tool: download_pdf_from_drive
# ─────────────────────────────────────────────────────────────────────────────

async def download_pdf_from_drive(
    file_id: str,
    oauth_token: str,
) -> tuple[bytes, str]:
    """
    TOOL: download_pdf_from_drive
    ──────────────────────────────
    Downloads the source file from Drive as PDF bytes.

    Handles two mimeTypes automatically:
      • application/vnd.google-apps.presentation → export to PDF
      • Everything else (PDF, .pptx, etc.)       → download alt=media

    Returns:
        (pdf_bytes, filename)  — raw bytes and the original filename.

    Raises:
        DriveError on any API or HTTP failure.
    """
    async with httpx.AsyncClient(follow_redirects=True, timeout=60) as client:
        # Step 1: Get file metadata to check mimeType and name
        meta_resp = await client.get(
            f"{DRIVE_API}/files/{file_id}",
            headers=_auth_headers(oauth_token),
            params={"fields": "id,name,mimeType,size"},
        )
        _check_response(meta_resp, "download_pdf_from_drive (metadata)")
        meta = meta_resp.json()

        filename = meta.get("name", "lecture.pdf")
        mime_type = meta.get("mimeType", "")

        # Step 2: Download or Export
        if mime_type == "application/vnd.google-apps.presentation":
            # Google Slides → export as PDF
            download_resp = await client.get(
                f"{DRIVE_API}/files/{file_id}/export",
                headers=_auth_headers(oauth_token),
                params={"mimeType": "application/pdf"},
            )
        else:
            # Regular file → download binary
            download_resp = await client.get(
                f"{DRIVE_API}/files/{file_id}",
                headers=_auth_headers(oauth_token),
                params={"alt": "media"},
            )

        _check_response(download_resp, "download_pdf_from_drive (content)")
        if not download_resp.content:
            raise DriveError("[download_pdf_from_drive] Downloaded file is empty.")
        return download_resp.content, filename

# ── Simple Explanation (download_pdf_from_drive) ──────────────────────────────
# 1. Takes the Drive `file_id` and user's login token (`oauth_token`).
# 2. First asks Google Drive what kind of file it is (`mimeType`) and its name.
# 3. If it's a Google Slides presentation, asks Google to export it as a PDF.
#    If it's already a PDF, downloads the raw file directly (`alt=media`).
# 4. Keeps the PDF purely in RAM (`download_resp.content` bytes — never saved
#    to your hard drive) and returns `(pdf_bytes, filename)`.


# ─────────────────────────────────────────────────────────────────────────────
# Tool: ensure_study_guides_folder
# ─────────────────────────────────────────────────────────────────────────────

async def ensure_study_guides_folder(oauth_token: str) -> str:
    """
    TOOL: ensure_study_guides_folder
    ──────────────────────────────────
    Finds the "Classroom AI Study Guides" folder in the user's Drive root.
    Creates it if it doesn't exist. Returns the folder ID.

    Idempotent — always safe to call. The folder is tagged with the same
    appProperties so it can be identified by this app later.
    """
    # Search for existing folder
    query = (
        f"name='{FOLDER_NAME}' "
        f"and mimeType='application/vnd.google-apps.folder' "
        f"and trashed=false"
    )

    async with httpx.AsyncClient() as client:
        search_resp = await client.get(
            f"{DRIVE_API}/files",
            headers=_auth_headers(oauth_token),
            params={
                "q": query,
                "fields": "files(id,name)",
                "pageSize": 1,
            },
        )
        _check_response(search_resp, "ensure_study_guides_folder (search)")

        files = search_resp.json().get("files", [])
        if files:
            return files[0]["id"]   # Folder already exists

        # Create the folder
        create_resp = await client.post(
            f"{DRIVE_API}/files",
            headers=_auth_headers(oauth_token),
            json={
                "name": FOLDER_NAME,
                "mimeType": "application/vnd.google-apps.folder",
                "appProperties": {"created_by_app": APP_NAME},
            },
        )
        _check_response(create_resp, "ensure_study_guides_folder (create)")
        return create_resp.json()["id"]

# ── Simple Explanation (ensure_study_guides_folder) ───────────────────────────
# 1. Searches the user's Google Drive for a non-trashed folder named
#    "Classroom AI Study Guides".
# 2. If that folder already exists, returns its folder ID right away.
# 3. If it doesn't exist yet, creates it (tagged with our `created_by_app`
#    sticky note) and returns the new folder ID.


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _escape_query_value(value: str) -> str:
    """Escape single quotes and backslashes for Google Drive query literals."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _auth_headers(oauth_token: str) -> dict:
    """Standard Google API auth headers."""
    return {
        "Authorization": f"Bearer {oauth_token}",
        "Accept": "application/json",
    }


def _check_response(resp: httpx.Response, context: str) -> None:
    """Raise DriveError for non-2xx responses with a helpful message."""
    if resp.status_code == 401:
        raise DriveError(
            f"[{context}] OAuth token expired or invalid (401). "
            "The Chrome Extension should refresh the token and retry."
        )
    if resp.status_code == 403:
        raise DriveError(
            f"[{context}] Permission denied (403). "
            "Check that the required Drive OAuth scopes are granted."
        )
    if resp.status_code == 404:
        raise DriveError(f"[{context}] File not found (404). Check the file_id.")
    if not resp.is_success:
        raise DriveError(
            f"[{context}] Drive API error {resp.status_code}: {resp.text[:300]}"
        )
