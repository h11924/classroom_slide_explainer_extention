# Classroom Slide Explainer

AI-powered Chrome Extension (Manifest V3) and Python backend that converts lecture PDFs and Google Slides from Google Classroom and Google Drive into formatted Google Doc study guides — complete with per-slide plain-English explanations, real-world analogies, key terms/formulas, inline slide screenshots, and an end-of-lecture master summary.

## Stack
- **Backend:** Python 3.12+, FastAPI, FastMCP (`mcp` 1.x/2.x), PyMuPDF, LiteLLM (Gemini / Groq / OpenAI fallback), LangSmith
- **Frontend:** Chrome Extension Manifest V3 (popup UI, background service worker, Classroom/Drive/Slides content script, options page)
- **Storage:** Google Drive `appProperties` (zero external database)
- **Output:** Google Docs API (with temporary Drive upload + automatic cleanup for inline slide PNGs)

## Project Structure
```text
classroom-slide-explainer/
├── backend/
│   ├── app/
│   │   ├── tools/
│   │   │   ├── pdf_reader.py       # In-memory PDF text extraction, injection sanitization, 200-page chunking, PNG rendering
│   │   │   ├── slide_explainer.py  # 3-level hierarchical RAG + LiteLLM + vision fallback for sparse slides
│   │   │   ├── drive_tools.py      # Duplicate lookup, history listing, PDF/Slides download, folder setup
│   │   │   └── docs_writer.py      # Formatted Google Doc builder + reverse-index inline slide images
│   │   ├── evals/
│   │   │   └── eval_pipeline.py    # Automated offline & live evaluation suite
│   │   ├── agent.py                # End-to-end orchestrator with progress callbacks
│   │   ├── config.py               # Pydantic settings + .env loader
│   │   ├── main.py                 # FastAPI HTTP API + async job progress endpoints
│   │   └── mcp_server.py           # FastMCP / MCPServer tool server
│   ├── tests/                      # Pytest suite (unit + FastAPI + MCP + evals)
│   ├── .env.example
│   └── pyproject.toml
└── extension/
    ├── icons/                      # Extension PNG icons (16, 48, 128)
    ├── src/
    │   ├── url_parser.js           # Drive/Slides/Classroom URL & DOM link parser
    │   └── api_client.js           # FastAPI client + 401 OAuth token refresh
    ├── tests/
    │   └── extension.test.mjs      # Node.js unit tests
    ├── background.js               # MV3 service worker (OAuth + background polling)
    ├── content.js                  # Classroom/Drive/Slides page detector
    ├── manifest.json               # Chrome Extension Manifest V3
    ├── options.html / options.js   # Backend URL & Google sign-out settings
    └── popup.html / .css / .js     # Explain & History popup UI
```

## Backend Setup & Run

1. **Install dependencies**
   ```powershell
   cd backend
   uv sync
   ```

2. **Configure environment**
   Copy `backend/.env.example` to `backend/.env` and fill in your API keys (`GEMINI_API_KEY`, optional `GROQ_API_KEY` / `OPENAI_API_KEY`, optional `LANGSMITH_API_KEY`).

3. **Start the FastAPI server**
   ```powershell
   cd backend
   uv run uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
   ```
   Verify health at `http://localhost:8000/health`.

4. **Optional: Run the MCP server**
   ```powershell
   cd backend
   uv run mcp dev app/mcp_server.py
   ```

## API Endpoints
- `GET /health` — Server status, slide cap, and active primary model
- `POST /api/v1/study-guides/lookup` — Fast duplicate check (`Bearer <oauth_token>`, `{ "file_id": "..." }`)
- `POST /api/v1/study-guides/generate` — Synchronous full pipeline (returns `doc_url`, `parts`, `slide_count`)
- `POST /api/v1/study-guides/generate-async` — Starts background job (`{ "job_id": "...", "status": "running" }`)
- `GET /api/v1/study-guides/jobs/{job_id}` — Poll live stage, progress percentage, and final result
- `GET /api/v1/study-guides/history?search=...` — List generated study guides from Drive

## Chrome Extension Setup

1. Create a **Chrome Extension OAuth 2.0 Client ID** in Google Cloud Console (enable **Google Drive API** and **Google Docs API**).
2. Replace `YOUR_GOOGLE_CLIENT_ID.apps.googleusercontent.com` in `extension/manifest.json` with your Client ID.
3. Open `chrome://extensions`, enable **Developer mode**, click **Load unpacked**, and select the `extension/` folder.
4. Open a Google Drive PDF, Google Slides deck, or Google Classroom page with attached slides, click the **Classroom Slide Explainer** icon, sign in with Google, and click **Explain Slides with AI**.

## Running Tests & Evals

- **Backend unit & integration tests (55 tests):**
  ```powershell
  cd backend
  .\.venv\Scripts\pytest.exe -v
  ```
- **Offline pipeline evaluation suite:**
  ```powershell
  cd backend
  .\.venv\Scripts\python.exe -m app.evals.eval_pipeline
  ```
- **Chrome Extension unit tests:**
  ```powershell
  node --test extension/tests/extension.test.mjs
  ```
