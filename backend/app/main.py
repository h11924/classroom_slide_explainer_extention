"""
main.py
────────
FastAPI entrypoint — the HTTP server the Chrome Extension talks to.

Endpoints:
  GET  /health                              → Health check (confirms server is up)
  POST /api/v1/study-guides/lookup          → Fast duplicate check (before showing popup)
  POST /api/v1/study-guides/generate        → Full synchronous pipeline (file_id + OAuth token)
  POST /api/v1/study-guides/generate-async  → Starts background job and returns job_id
  GET  /api/v1/study-guides/jobs/{job_id}   → Polls progress + final result for async job
  GET  /api/v1/study-guides/history         → Returns history list for the popup's History Panel

The Chrome Extension:
  1. Calls /lookup FIRST (fast, no LLM) to decide which button to show.
  2. If new: calls /generate-async (or /generate) on button click.
  3. Calls /history when the user opens the History Panel tab.

CORS is configured to allow requests from Chrome Extension origins.
"""

import asyncio
import os
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field

from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from app.agent import GenerateResult, generate_study_guide
from app.config import settings
from app.tools.drive_tools import DriveError, find_existing_study_guide, list_study_guides

MAX_JOB_HISTORY = 100


# ─────────────────────────────────────────────────────────────────────────────
# In-Memory Async Job Store (for progress polling from Extension)
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class JobState:
    job_id: str
    file_id: str
    status: str = "queued"      # "queued" | "running" | "completed" | "failed"
    stage: str = "Queued..."
    progress: int = 0           # 0..100
    result: dict | None = None
    error: str | None = None
    error_status: int = 500
    created_at: float = field(default_factory=time.time)


_jobs: dict[str, JobState] = {}
_job_tasks: set[asyncio.Task] = set()


def _prune_old_jobs() -> None:
    """Keep bounded memory by removing oldest finished jobs beyond MAX_JOB_HISTORY."""
    if len(_jobs) <= MAX_JOB_HISTORY:
        return
    finished = sorted(
        (j for j in _jobs.values() if j.status in ("completed", "failed")),
        key=lambda j: j.created_at,
    )
    excess = len(_jobs) - MAX_JOB_HISTORY
    for job in finished[:excess]:
        _jobs.pop(job.job_id, None)


# ─────────────────────────────────────────────────────────────────────────────
# App Lifespan
# ─────────────────────────────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Startup / shutdown events."""
    if settings.langsmith_tracing and settings.langsmith_api_key:
        os.environ["LANGSMITH_API_KEY"] = settings.langsmith_api_key
        os.environ["LANGSMITH_TRACING"] = "true"
        os.environ["LANGSMITH_PROJECT"] = settings.langsmith_project
        print(f"✅ LangSmith tracing enabled → project: {settings.langsmith_project}")
    else:
        print("ℹ️  LangSmith tracing disabled (set LANGSMITH_TRACING=true to enable)")

    yield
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

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # Restrict to your extension ID in production
    allow_credentials=True,
    allow_methods=["GET", "POST", "OPTIONS"],
    allow_headers=["*"],
)


# ─────────────────────────────────────────────────────────────────────────────
# Request / Response Models
# ─────────────────────────────────────────────────────────────────────────────

class GenerateRequest(BaseModel):
    file_id: str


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
    parts: list[dict] = Field(default_factory=list)


class AsyncJobStartResponse(BaseModel):
    job_id: str
    status: str


class JobStatusResponse(BaseModel):
    job_id: str
    file_id: str
    status: str           # "queued" | "running" | "completed" | "failed"
    stage: str
    progress: int
    result: GenerateResponse | None = None
    error: str | None = None
    error_status: int | None = None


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
    """
    oauth_token = _extract_bearer(authorization)
    try:
        existing = await find_existing_study_guide(
            source_pdf_id=body.file_id,
            oauth_token=oauth_token,
        )
    except DriveError as e:
        raise HTTPException(status_code=_status_from_error(str(e)), detail=str(e)) from e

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
    Full synchronous pipeline endpoint.
    """
    oauth_token = _extract_bearer(authorization)
    result = await generate_study_guide(
        file_id=body.file_id,
        oauth_token=oauth_token,
    )
    if result.status == "error":
        raise HTTPException(
            status_code=_status_from_error(result.message),
            detail=result.message,
        )
    return _to_generate_response(result)


@app.post("/api/v1/study-guides/generate-async", response_model=AsyncJobStartResponse)
async def generate_async(
    body: GenerateRequest,
    authorization: str = Header(..., description="Bearer <google_oauth_token>"),
):
    """
    Start study guide generation in the background and return a `job_id`
    so the Chrome Extension can poll live step-by-step progress.
    """
    oauth_token = _extract_bearer(authorization)
    _prune_old_jobs()

    job_id = uuid.uuid4().hex
    job = JobState(job_id=job_id, file_id=body.file_id, status="running", stage="Starting...", progress=2)
    _jobs[job_id] = job

    async def _runner() -> None:
        async def _on_progress(stage: str, done: int, total: int) -> None:
            job.stage = stage
            job.progress = max(0, min(100, int((done / max(1, total)) * 100)))

        try:
            result = await generate_study_guide(
                file_id=body.file_id,
                oauth_token=oauth_token,
                on_progress=_on_progress,
            )
            if result.status == "error":
                job.status = "failed"
                job.error = result.message
                job.error_status = _status_from_error(result.message)
            else:
                job.status = "completed"
                job.progress = 100
                job.stage = result.message
                job.result = _to_generate_response(result).model_dump()
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)
            job.error_status = _status_from_error(str(exc))

    task = asyncio.create_task(_runner())
    _job_tasks.add(task)
    task.add_done_callback(_job_tasks.discard)

    return AsyncJobStartResponse(job_id=job_id, status=job.status)


@app.get("/api/v1/study-guides/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job_status(job_id: str):
    """Poll progress and result for a background generation job."""
    job = _jobs.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="Job not found")

    return JobStatusResponse(
        job_id=job.job_id,
        file_id=job.file_id,
        status=job.status,
        stage=job.stage,
        progress=job.progress,
        result=GenerateResponse(**job.result) if job.result else None,
        error=job.error,
        error_status=job.error_status if job.status == "failed" else None,
    )


@app.get("/api/v1/study-guides/history", response_model=HistoryResponse)
async def get_history(
    search: str = "",
    authorization: str = Header(..., description="Bearer <google_oauth_token>"),
):
    """
    Returns all study guides created by this app in the user's Drive.
    Powers the History Panel in the Chrome Extension popup.
    """
    oauth_token = _extract_bearer(authorization)
    try:
        guides = await list_study_guides(oauth_token=oauth_token, search_query=search)
    except DriveError as e:
        raise HTTPException(status_code=_status_from_error(str(e)), detail=str(e)) from e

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
    token = authorization[len("Bearer "):].strip()
    if not token:
        raise HTTPException(status_code=401, detail="Empty OAuth token")
    return token


def _status_from_error(message: str) -> int:
    """Map Drive/OAuth error strings to appropriate HTTP status codes."""
    if "(401)" in message or "expired or invalid" in message.lower():
        return 401
    if "(403)" in message or "permission denied" in message.lower():
        return 403
    if "(404)" in message or "not found" in message.lower():
        return 404
    return 500


def _to_generate_response(result: GenerateResult) -> GenerateResponse:
    return GenerateResponse(
        status=result.status,
        doc_id=result.doc_id,
        doc_url=result.doc_url,
        title=result.title,
        message=result.message,
        slide_count=result.slide_count,
        parts=result.parts,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Dev entry point
# ─────────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True)
