# classroom_slide_explainer_extention

AI-powered Chrome Extension that explains lecture PDFs/PPTs from Google Classroom and Google Drive — generating a formatted Google Doc study guide with per-slide explanations, real-world analogies, key terms, and an end-of-lecture master summary.

## Stack
- **Backend:** Python 3.12+, FastAPI, FastMCP, PyMuPDF, LiteLLM (Gemini), LangSmith
- **Frontend:** Chrome Extension Manifest V3
- **Storage:** Google Drive `appProperties` (zero external database)
- **Output:** Google Docs API

## Project Structure
```
classroom-slide-explainer/
├── backend/
│   ├── app/
│   │   ├── tools/        # pdf_reader, slide_explainer, drive_tools, docs_writer
│   │   ├── agent.py      # Pipeline orchestrator
│   │   ├── mcp_server.py # FastMCP server
│   │   └── main.py       # FastAPI server
└── extension/            # Chrome Extension MV3 (coming soon)
```
