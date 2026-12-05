"""Unit tests for app.tools.drive_tools using httpx.MockTransport."""

import httpx
import pytest

from app.tools.drive_tools import (
    DriveError,
    download_pdf_from_drive,
    ensure_study_guides_folder,
    find_existing_study_guide,
    list_study_guides,
)


def _patch_httpx(monkeypatch, handler):
    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient

    class PatchedClient(real_async_client):
        def __init__(self, *args, **kwargs):
            kwargs["transport"] = transport
            super().__init__(*args, **kwargs)

    monkeypatch.setattr("app.tools.drive_tools.httpx.AsyncClient", PatchedClient)


class TestFindExistingStudyGuide:

    async def test_returns_ref_when_found(self, monkeypatch):
        seen_params = {}

        def handler(request: httpx.Request) -> httpx.Response:
            seen_params.update(dict(request.url.params))
            assert request.headers["Authorization"] == "Bearer tok-123"
            return httpx.Response(
                200,
                json={
                    "files": [
                        {
                            "id": "doc-99",
                            "name": "📚 Study Guide — Lecture 1",
                            "webViewLink": "https://docs.google.com/document/d/doc-99/edit",
                            "appProperties": {"source_pdf_id": "pdf'1"},
                            "createdTime": "2026-01-01T00:00:00Z",
                        }
                    ]
                },
            )

        _patch_httpx(monkeypatch, handler)
        ref = await find_existing_study_guide("pdf'1", "tok-123")
        assert ref is not None
        assert ref.doc_id == "doc-99"
        assert ref.title == "📚 Study Guide — Lecture 1"
        assert "pdf\\'1" in seen_params["q"]

    async def test_returns_none_when_empty(self, monkeypatch):
        _patch_httpx(monkeypatch, lambda req: httpx.Response(200, json={"files": []}))
        assert await find_existing_study_guide("pdf-1", "tok") is None


class TestListStudyGuides:

    async def test_lists_and_filters_by_search_query(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "files": [
                        {"id": "d1", "name": "Study Guide — Biology", "appProperties": {"source_pdf_id": "p1"}, "createdTime": "2026-01-02"},
                        {"id": "d2", "name": "Study Guide — Calculus", "appProperties": {"source_pdf_id": "p2"}, "createdTime": "2026-01-01"},
                    ]
                },
            )

        _patch_httpx(monkeypatch, handler)
        all_guides = await list_study_guides("tok")
        assert len(all_guides) == 2

        filtered = await list_study_guides("tok", search_query="calc")
        assert len(filtered) == 1
        assert filtered[0].doc_id == "d2"


class TestDownloadPdfFromDrive:

    async def test_downloads_binary_pdf(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=b"%PDF-1.4 binary")
            return httpx.Response(
                200,
                json={"id": "f1", "name": "week1.pdf", "mimeType": "application/pdf"},
            )

        _patch_httpx(monkeypatch, handler)
        data, name = await download_pdf_from_drive("f1", "tok")
        assert data == b"%PDF-1.4 binary"
        assert name == "week1.pdf"

    async def test_exports_google_slides_as_pdf(self, monkeypatch):
        export_called = False

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal export_called
            if request.url.path.endswith("/export"):
                export_called = True
                assert request.url.params.get("mimeType") == "application/pdf"
                return httpx.Response(200, content=b"%PDF-1.4 exported")
            return httpx.Response(
                200,
                json={
                    "id": "s1",
                    "name": "Slides Deck",
                    "mimeType": "application/vnd.google-apps.presentation",
                },
            )

        _patch_httpx(monkeypatch, handler)
        data, name = await download_pdf_from_drive("s1", "tok")
        assert export_called
        assert data == b"%PDF-1.4 exported"
        assert name == "Slides Deck"

    async def test_empty_download_raises_drive_error(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.url.params.get("alt") == "media":
                return httpx.Response(200, content=b"")
            return httpx.Response(200, json={"id": "f1", "name": "empty.pdf", "mimeType": "application/pdf"})

        _patch_httpx(monkeypatch, handler)
        with pytest.raises(DriveError, match="empty"):
            await download_pdf_from_drive("f1", "tok")


class TestEnsureStudyGuidesFolder:

    async def test_returns_existing_folder_id(self, monkeypatch):
        _patch_httpx(monkeypatch, lambda req: httpx.Response(200, json={"files": [{"id": "folder-1"}]}))
        assert await ensure_study_guides_folder("tok") == "folder-1"

    async def test_creates_folder_when_missing(self, monkeypatch):
        def handler(request: httpx.Request) -> httpx.Response:
            if request.method == "GET":
                return httpx.Response(200, json={"files": []})
            assert request.method == "POST"
            return httpx.Response(200, json={"id": "folder-new"})

        _patch_httpx(monkeypatch, handler)
        assert await ensure_study_guides_folder("tok") == "folder-new"


class TestDriveErrorMapping:

    @pytest.mark.parametrize(
        "status_code,expected_fragment",
        [
            (401, "expired or invalid (401)"),
            (403, "Permission denied (403)"),
            (404, "File not found (404)"),
            (500, "Drive API error 500"),
        ],
    )
    async def test_http_errors_raise_drive_error(self, monkeypatch, status_code, expected_fragment):
        _patch_httpx(monkeypatch, lambda req: httpx.Response(status_code, text="fail"))
        with pytest.raises(DriveError) as exc:
            await find_existing_study_guide("f1", "tok")
        assert expected_fragment in str(exc.value)
