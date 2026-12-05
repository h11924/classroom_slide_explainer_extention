"""Unit tests for app.mcp_server tools and app.evals.eval_pipeline."""

from unittest.mock import AsyncMock

import httpx

from app.agent import GenerateResult
from app.evals.eval_pipeline import run_eval_suite
from app.mcp_server import (
    debug_explain_pdf_url,
    find_existing_guide,
    generate_study_guide,
    list_all_study_guides,
)
from app.tools.drive_tools import StudyGuideRef
from app.tools.pdf_reader import PDFReadResult, SlideData
from app.tools.slide_explainer import (
    DeckOverview,
    ExplainSlidesResult,
    MasterSummary,
    SlideExplanation,
)


class TestMcpTools:

    async def test_generate_and_lookup_and_list(self, monkeypatch):
        monkeypatch.setattr(
            "app.mcp_server._generate",
            AsyncMock(return_value=GenerateResult(
                status="created",
                doc_id="d1",
                doc_url="https://docs/d1",
                title="Guide",
                message="Done",
                slide_count=3,
                parts=[{"doc_id": "d1"}],
            )),
        )
        gen = await generate_study_guide("f1", "tok")
        assert gen["status"] == "created"
        assert gen["parts"] == [{"doc_id": "d1"}]

        monkeypatch.setattr(
            "app.mcp_server._find",
            AsyncMock(return_value=StudyGuideRef("d1", "https://docs/d1", "Guide", "f1", "2026-01-01")),
        )
        found = await find_existing_guide("f1", "tok")
        assert found["found"] is True

        monkeypatch.setattr("app.mcp_server._find", AsyncMock(return_value=None))
        not_found = await find_existing_guide("f1", "tok")
        assert not_found["found"] is False

        monkeypatch.setattr(
            "app.mcp_server._list",
            AsyncMock(return_value=[StudyGuideRef("d1", "https://docs/d1", "Guide", "f1", "2026-01-01")]),
        )
        listed = await list_all_study_guides("tok")
        assert listed["count"] == 1

    async def test_debug_explain_pdf_url(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"%PDF-mock")

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        class PatchedClient(real_client):
            def __init__(self, *args, **kwargs):
                kwargs["transport"] = transport
                super().__init__(*args, **kwargs)

        monkeypatch.setattr("app.mcp_server.httpx.AsyncClient", PatchedClient)
        monkeypatch.setattr(
            "app.mcp_server.read_pdf_bytes",
            lambda **kw: PDFReadResult(
                slides=[SlideData(1, "text", "text", b"png", False, 4)],
                total_slides=1,
                pdf_title="Debug Deck",
            ),
        )
        monkeypatch.setattr(
            "app.mcp_server.explain_slides",
            AsyncMock(return_value=ExplainSlidesResult(
                deck_overview=DeckOverview("Topic", {"Slides 1": "Intro"}, "Narr"),
                slide_explanations=[SlideExplanation(1, "Plain", "Analogy", ["T1"])],
                master_summary=MasterSummary("Big", ["Exam 1"]),
            )),
        )

        out = await debug_explain_pdf_url("https://example.com/test.pdf")
        assert out["total_slides"] == 1
        assert out["deck_overview"]["course_topic"] == "Topic"
        assert out["master_summary"]["exam_takeaways"] == ["Exam 1"]


class TestEvalSuite:

    async def test_offline_eval_suite_passes(self):
        results = await run_eval_suite(live=False)
        assert len(results) == 2
        assert all(r.passed for r in results)
