"""
main.py
────────
FastAPI entrypoint — the HTTP server the Chrome Extension talks to.

Endpoints:
  GET  /health                        → Health check (confirms server is up)
  POST /api/v1/study-guides/generate  → Full pipeline (file_id + OAuth token)
  POST /api/v1/study-guides/lookup    → Fast duplicate check (before showing popup)
  GET  /api/v1/study-guides/history   → Returns history list for the popup's History Panel

The Chrome Extension:
  1. Calls /lookup FIRST (fast, no LLM) to decide which button to show.
  2. If new: calls /generate (slow, full pipeline) on button click.
  3. Calls /history when the user opens the History Panel tab.

CORS is configured to allow requests from Chrome Extension origins.
"""

from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from app.agent import generate_study_guide
from app.tools.drive_tools import find_existing_study_guide, list_study_guides
from app.config import settings


# ─────────────────────────────────────────────────────────────────────────────
# App Lifespan
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown events."""
    # Configure LangSmith tracing on startup if enabled
    if settings.langsmith_tracing and settings.langsmith_api_key:
        import os
        os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
        print(f"✅ LangSmith tracing enabled → project: {settings.langsmith_project}")
    else:
        print("ℹ️  LangSmith tracing disabled (set LANGSMITH_TRACING=true to enable)")

    yield  # App runs here
    print("🛑 Shutting down Classroom Slide Explainer backend...")


# ─────────────────────────────────────────────────────────────────────────────
# FastAPI App
# ─────────────────────────────────────────────────────────────────────────────

app = FastAPI(
    title="Classroom Slide Explainer API",
    description="AI-powered lecture PDF → Google Doc study guide generator",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS — Chrome Extensions use the chrome-extension:// scheme
# We allow all origins in development; restrict this in production hosting.
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # TODO: Restrict to your extension ID in production
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────────────────────────────────────
# Request / Response Models
# ─────────────────────────────────────────────────────────────────────────────

class GenerateRequest(BaseModel):
    file_id: str
    # OAuth token is passed via Authorization header (not in body — more secure)


class LookupRequest(BaseModel):
    file_id: str


class LookupResponse(BaseModel):
    found: bool
    doc_url: str | None = None
    doc_id: str | None = None
    title: str | None = None


class GenerateResponse(BaseModel):
    status: str           # "existing" | "created" | "error"
    doc_id: str = ""
    doc_url: str = ""
    title: str = ""
    message: str = ""
    slide_count: int = 0


class HistoryResponse(BaseModel):
    guides: list[dict]
    count: int


# ─────────────────────────────────────────────────────────────────────────────
# Routes
# ─────────────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health_check():
    """Health check endpoint. Returns 200 if the server is running."""
    return {
        "status": "ok",
        "service": "classroom-slide-explainer",
        "version": "0.1.0",
        "max_slides": settings.max_slides,
        "primary_model": settings.primary_model,
    }


@app.post("/api/v1/study-guides/lookup", response_model=LookupResponse)
async def lookup_study_guide(
    body: LookupRequest,
    authorization: str = Header(..., description="Bearer <google_oauth_token>"),
):
    """
    Fast duplicate check — called by the extension popup on load.
    Returns immediately without touching the LLM.
    The extension uses this to show "Open Existing" vs "Explain Slides" button.
    """
    oauth_token = _extract_bearer(authorization)
    existing = await find_existing_study_guide(
        source_pdf_id=body.file_id,
        oauth_token=oauth_token,
    )
    if existing:
        return LookupResponse(
            found=True,
            doc_url=existing.doc_url,
            doc_id=existing.doc_id,
            title=existing.title,
        )
    return LookupResponse(found=False)


@app.post("/api/v1/study-guides/generate", response_model=GenerateResponse)
async def generate(
    body: GenerateRequest,
    authorization: str = Header(..., description="Bearer <google_oauth_token>"),
):
    """
    Full pipeline endpoint. Called when the user clicks "Explain Slides with AI".
    This may take 30–90 seconds for large decks — the Chrome Extension should
    show a loading/progress state while polling or waiting.
    """
    oauth_token = _extract_bearer(authorization)
    result = await generate_study_guide(
        file_id=body.file_id,
        oauth_token=oauth_token,
    )
    if result.status == "error":
        raise HTTPException(status_code=500, detail=result.message)
    return GenerateResponse(
        status=result.status,
        doc_id=result.doc_id,
        doc_url=result.doc_url,
        title=result.title,
        message=result.message,
        slide_count=result.slide_count,
    )


@app.get("/api/v1/study-guides/history", response_model=HistoryResponse)
async def get_history(
    search: str = "",
    authorization: str = Header(..., description="Bearer <google_oauth_token>"),
):
    """
    Returns all study guides created by this app in the user's Drive.
    Powers the History Panel in the Chrome Extension popup.
    Optional ?search=<query> for client-side title filtering.
    """
    oauth_token = _extract_bearer(authorization)
    guides = await list_study_guides(oauth_token=oauth_token, search_query=search)
    return HistoryResponse(
        guides=[
            {
                "doc_id": g.doc_id,
                "doc_url": g.doc_url,
                "title": g.title,
                "source_pdf_id": g.source_pdf_id,
                "created_time": g.created_time,
            }
            for g in guides
        ],
        count=len(guides),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Internal Helpers
# ─────────────────────────────────────────────────────────────────────────────

def _extract_bearer(authorization: str) -> str:
    """Extract OAuth token from 'Bearer <token>' header."""
    if not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Authorization header must be 'Bearer <oauth_token>'",
        )
    return authorization[len("Bearer "):]


# ─────────────────────────────────────────────────────────────────────────────
# Dev entry point
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
