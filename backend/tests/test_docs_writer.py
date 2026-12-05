"""Unit tests for app.tools.docs_writer using mocked Drive/Docs HTTP calls."""

import json

import httpx
import pytest

from app.tools.docs_writer import DocsWriterError, create_study_guide_doc
from app.tools.pdf_reader import SlideData
from app.tools.slide_explainer import (
    DeckOverview,
    ExplainSlidesResult,
    MasterSummary,
    SlideExplanation,
)


def _sample_inputs():
    slides = [
        SlideData(slide_number=1, raw_text="S1", clean_text="S1", png_bytes=b"PNG1", is_sparse=False, char_count=2),
        SlideData(slide_number=2, raw_text="S2", clean_text="S2", png_bytes=b"PNG2", is_sparse=False, char_count=2),
    ]
    explain_result = ExplainSlidesResult(
        deck_overview=DeckOverview(
            course_topic="Thermodynamics",
            section_map={"Slides 1-2": "Laws"},
            key_narrative="Energy conservation and entropy.",
        ),
        slide_explanations=[
            SlideExplanation(1, "First law explanation.", "Bank account analogy.", ["ΔU = Q - W"]),
            SlideExplanation(2, "Second law explanation.", "Messy room analogy.", ["Entropy"]),
        ],
        master_summary=MasterSummary(
            big_picture="Energy is conserved; entropy increases.",
            exam_takeaways=["First law = conservation", "Second law = entropy"],
        ),
    )
    return slides, explain_result


def _patch_httpx(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class PatchedClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.tools.docs_writer.httpx.AsyncClient", PatchedClient)


class TestCreateStudyGuideDoc:

    async def test_builds_doc_inserts_images_in_reverse_order_and_cleans_temp_files(self, monkeypatch):
        events = []
        image_insert_indices = []
        deleted_files = []
        committed_props = {}
        temp_counter = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal temp_counter
            url = str(request.url)

            # 1. Create empty doc in folder
            if request.method == "POST" and url.startswith("https://www.googleapis.com/drive/v3/files?"):
                body = json.loads(request.content)
                assert body["parents"] == ["folder-abc"]
                events.append("create_doc")
                return httpx.Response(200, json={"id": "doc-xyz"})

            # 2. Upload temp PNG
            if request.method == "POST" and "upload/drive/v3/files" in url:
                temp_counter += 1
                tid = f"tmp-{temp_counter}"
                events.append(f"upload_tmp:{tid}")
                return httpx.Response(200, json={"id": tid})

            # 3. Grant temporary anyone:reader permission
            if request.method == "POST" and "/permissions" in url:
                events.append("set_public")
                return httpx.Response(200, json={"id": "perm-1"})

            # 4. Delete temp PNG (or doc)
            if request.method == "DELETE":
                fid = request.url.path.split("/")[-1]
                deleted_files.append(fid)
                events.append(f"delete:{fid}")
                return httpx.Response(204)

            # 5. GET document layout
            if request.method == "GET" and "docs.googleapis.com/v1/documents/doc-xyz" in url:
                return httpx.Response(
                    200,
                    json={
                        "body": {
                            "content": [
                                {"startIndex": 1, "endIndex": 35, "paragraph": {"elements": [{"textRun": {"content": "📚 Study Guide — Thermo\n"}}]}},
                                {"startIndex": 100, "endIndex": 112, "paragraph": {"elements": [{"textRun": {"content": "📌 Slide 1\n"}}]}},
                                {"startIndex": 250, "endIndex": 262, "paragraph": {"elements": [{"textRun": {"content": "📌 Slide 2\n"}}]}},
                                {"startIndex": 400, "endIndex": 432, "paragraph": {"elements": [{"textRun": {"content": "📚 END-OF-LECTURE MASTER SUMMARY\n"}}]}},
                            ]
                        }
                    },
                )

            # 6. Docs batchUpdate
            if request.method == "POST" and ":batchUpdate" in url:
                payload = json.loads(request.content)
                for req in payload["requests"]:
                    if "insertInlineImage" in req:
                        image_insert_indices.append(req["insertInlineImage"]["location"]["index"])
                events.append("batch_update")
                return httpx.Response(200, json={})

            # 7. Commit appProperties
            if request.method == "PATCH" and "/drive/v3/files/doc-xyz" in url:
                committed_props.update(json.loads(request.content)["appProperties"])
                events.append("commit_props")
                return httpx.Response(200, json={"id": "doc-xyz", "appProperties": committed_props})

            raise AssertionError(f"Unexpected request: {request.method} {url}")

        _patch_httpx(monkeypatch, handler)
        monkeypatch.setattr("app.tools.docs_writer.asyncio.sleep", lambda *_: _noop_coro())

        slides, explain_result = _sample_inputs()
        result = await create_study_guide_doc(
            oauth_token="tok",
            folder_id="folder-abc",
            source_pdf_id="pdf-1",
            source_title="Thermo",
            slides=slides,
            explain_result=explain_result,
        )

        assert result.doc_id == "doc-xyz"
        # Slide 2 (index 262) must be inserted BEFORE Slide 1 (index 112)
        assert image_insert_indices == [262, 112]
        assert deleted_files == ["tmp-1", "tmp-2"]
        assert committed_props["source_pdf_id"] == "pdf-1"
        assert committed_props["slide_count"] == "2"
        assert events[-1] == "commit_props"

    async def test_failure_during_image_insert_cleans_temp_and_deletes_partial_doc(self, monkeypatch):
        deleted_ids = []
        committed = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal committed
            url = str(request.url)
            if request.method == "POST" and url.startswith("https://www.googleapis.com/drive/v3/files?"):
                return httpx.Response(200, json={"id": "partial-doc"})
            if request.method == "GET" and "docs.googleapis.com" in url:
                return httpx.Response(
                    200,
                    json={
                        "body": {
                            "content": [
                                {"startIndex": 50, "endIndex": 62, "paragraph": {"elements": [{"textRun": {"content": "📌 Slide 1\n"}}]}},
                            ]
                        }
                    },
                )
            if request.method == "POST" and "upload/drive/v3/files" in url:
                return httpx.Response(200, json={"id": "temp-png-99"})
            if request.method == "POST" and "/permissions" in url:
                return httpx.Response(500, text="permission error")
            if request.method == "DELETE":
                deleted_ids.append(request.url.path.split("/")[-1])
                return httpx.Response(204)
            if request.method == "POST" and ":batchUpdate" in url:
                return httpx.Response(200, json={})
            if request.method == "PATCH":
                committed = True
                return httpx.Response(200, json={})
            raise AssertionError(f"Unexpected: {request.method} {url}")

        _patch_httpx(monkeypatch, handler)
        slides, explain_result = _sample_inputs()

        with pytest.raises(DocsWriterError, match="partial doc deleted"):
            await create_study_guide_doc(
                oauth_token="tok",
                folder_id="folder-1",
                source_pdf_id="pdf-1",
                source_title="Thermo",
                slides=slides[:1],
                explain_result=explain_result,
            )

        assert "temp-png-99" in deleted_ids
        assert "partial-doc" in deleted_ids
        assert committed is False


async def _noop_coro():
    return None
