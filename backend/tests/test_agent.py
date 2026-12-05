"""Unit tests for app.agent.generate_study_guide."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

from app.agent import generate_study_guide
from app.tools.docs_writer import DocResult, DocsWriterError
from app.tools.drive_tools import DriveError, StudyGuideRef
from app.tools.pdf_reader import PDFReadError, PDFReadResult, SlideData
from app.tools.slide_explainer import (
    DeckOverview,
    ExplainSlidesResult,
    ExplainerError,
    MasterSummary,
    SlideExplanation,
)


def _chunk(title: str, count: int) -> PDFReadResult:
    slides = [
        SlideData(slide_number=i + 1, raw_text="x", clean_text="x", png_bytes=b"png", is_sparse=False, char_count=1)
        for i in range(count)
    ]
    return PDFReadResult(slides=slides, total_slides=count, pdf_title=title)


def _explain_res(count: int) -> ExplainSlidesResult:
    return ExplainSlidesResult(
        deck_overview=DeckOverview("Topic", {}, "Narrative"),
        slide_explanations=[SlideExplanation(i + 1, "Exp", "Analogy", []) for i in range(count)],
        master_summary=MasterSummary("Big", ["T1"]),
    )


class TestGenerateStudyGuide:

    async def test_returns_existing_immediately_without_calling_llm(self, monkeypatch):
        existing = StudyGuideRef(
            doc_id="doc-old",
            doc_url="https://docs.google.com/document/d/doc-old/edit",
            title="Existing Guide",
            source_pdf_id="pdf-1",
            created_time="2026-01-01",
        )
        monkeypatch.setattr("app.agent.find_existing_study_guide", AsyncMock(return_value=existing))
        download_mock = AsyncMock()
        monkeypatch.setattr("app.agent.download_pdf_from_drive", download_mock)

        res = await generate_study_guide("pdf-1", "tok")
        assert res.status == "existing"
        assert res.doc_id == "doc-old"
        download_mock.assert_not_called()

    async def test_multi_chunk_pipeline_creates_multiple_parts(self, monkeypatch):
        progress = []
        monkeypatch.setattr("app.agent.find_existing_study_guide", AsyncMock(return_value=None))
        monkeypatch.setattr("app.agent.download_pdf_from_drive", AsyncMock(return_value=(b"%PDF", "big.pdf")))
        monkeypatch.setattr(
            "app.agent.read_pdf_in_chunks",
            lambda **kw: [_chunk("big (Part 1/2)", 200), _chunk("big (Part 2/2)", 50)],
        )
        monkeypatch.setattr("app.agent.ensure_study_guides_folder", AsyncMock(return_value="folder-1"))
        monkeypatch.setattr(
            "app.agent.explain_slides",
            AsyncMock(side_effect=[_explain_res(200), _explain_res(50)]),
        )
        monkeypatch.setattr(
            "app.agent.create_study_guide_doc",
            AsyncMock(side_effect=[
                DocResult("d1", "https://docs/d1", "📚 Study Guide — big (Part 1/2)"),
                DocResult("d2", "https://docs/d2", "📚 Study Guide — big (Part 2/2)"),
            ]),
        )

        res = await generate_study_guide(
            "pdf-big",
            "tok",
            on_progress=lambda msg, done, total: progress.append((msg, done, total)),
        )
        assert res.status == "created"
        assert res.slide_count == 250
        assert len(res.parts) == 2
        assert res.doc_id == "d1"
        assert "2 parts" in res.message
        assert progress[-1][1] == 100

    async def test_error_propagation_at_each_stage(self, monkeypatch):
        monkeypatch.setattr("app.agent.find_existing_study_guide", AsyncMock(side_effect=DriveError("401 bad")))
        assert (await generate_study_guide("f", "t")).status == "error"

        monkeypatch.setattr("app.agent.find_existing_study_guide", AsyncMock(return_value=None))
        monkeypatch.setattr("app.agent.download_pdf_from_drive", AsyncMock(side_effect=DriveError("no download")))
        res = await generate_study_guide("f", "t")
        assert res.status == "error" and "download" in res.message

        monkeypatch.setattr("app.agent.download_pdf_from_drive", AsyncMock(return_value=(b"x", "a.pdf")))
        monkeypatch.setattr("app.agent.read_pdf_in_chunks", lambda **kw: (_ for _ in ()).throw(PDFReadError("corrupt")))
        res = await generate_study_guide("f", "t")
        assert res.status == "error" and "corrupt" in res.message

        monkeypatch.setattr("app.agent.read_pdf_in_chunks", lambda **kw: [_chunk("a", 1)])
        monkeypatch.setattr("app.agent.ensure_study_guides_folder", AsyncMock(side_effect=DriveError("no folder")))
        res = await generate_study_guide("f", "t")
        assert res.status == "error" and "folder" in res.message

        monkeypatch.setattr("app.agent.ensure_study_guides_folder", AsyncMock(return_value="fld"))
        monkeypatch.setattr("app.agent.explain_slides", AsyncMock(side_effect=ExplainerError("llm down")))
        res = await generate_study_guide("f", "t")
        assert res.status == "error" and "AI explanation failed" in res.message

        monkeypatch.setattr("app.agent.explain_slides", AsyncMock(return_value=_explain_res(1)))
        monkeypatch.setattr("app.agent.create_study_guide_doc", AsyncMock(side_effect=DocsWriterError("docs fail")))
        res = await generate_study_guide("f", "t")
        assert res.status == "error" and "Failed to build Google Doc" in res.message
