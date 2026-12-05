"""API integration tests for app.main using FastAPI TestClient."""

import time
from unittest.mock import AsyncMock

from fastapi.testclient import TestClient

from app.agent import GenerateResult
from app.main import app
from app.tools.drive_tools import DriveError, StudyGuideRef

client = TestClient(app)


class TestHealthAndAuth:

    def test_health_endpoint(self):
        resp = client.get("/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["status"] == "ok"
        assert data["service"] == "classroom-slide-explainer"

    def test_missing_bearer_prefix_returns_401(self):
        resp = client.post(
            "/api/v1/study-guides/lookup",
            json={"file_id": "abc"},
            headers={"Authorization": "Token xyz"},
        )
        assert resp.status_code == 401


class TestLookupAndHistory:

    def test_lookup_found_and_not_found(self, monkeypatch):
        monkeypatch.setattr(
            "app.main.find_existing_study_guide",
            AsyncMock(return_value=StudyGuideRef("d1", "https://docs/d1", "Guide 1", "f1", "2026-01-01")),
        )
        resp = client.post(
            "/api/v1/study-guides/lookup",
            json={"file_id": "f1"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        assert resp.json()["found"] is True
        assert resp.json()["doc_id"] == "d1"

        monkeypatch.setattr("app.main.find_existing_study_guide", AsyncMock(return_value=None))
        resp2 = client.post(
            "/api/v1/study-guides/lookup",
            json={"file_id": "f2"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp2.status_code == 200
        assert resp2.json()["found"] is False

    def test_lookup_maps_drive_401_to_http_401(self, monkeypatch):
        monkeypatch.setattr(
            "app.main.find_existing_study_guide",
            AsyncMock(side_effect=DriveError("[find] OAuth token expired or invalid (401).")),
        )
        resp = client.post(
            "/api/v1/study-guides/lookup",
            json={"file_id": "f1"},
            headers={"Authorization": "Bearer bad"},
        )
        assert resp.status_code == 401

    def test_history_endpoint(self, monkeypatch):
        monkeypatch.setattr(
            "app.main.list_study_guides",
            AsyncMock(return_value=[
                StudyGuideRef("d1", "https://docs/d1", "Guide 1", "p1", "2026-01-01"),
            ]),
        )
        resp = client.get(
            "/api/v1/study-guides/history?search=Guide",
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["count"] == 1
        assert data["guides"][0]["doc_id"] == "d1"


class TestGenerateSyncAndAsync:

    def test_generate_sync_includes_parts(self, monkeypatch):
        monkeypatch.setattr(
            "app.main.generate_study_guide",
            AsyncMock(return_value=GenerateResult(
                status="created",
                doc_id="d1",
                doc_url="https://docs/d1",
                title="Part 1",
                message="Created 2 parts",
                slide_count=220,
                parts=[
                    {"doc_id": "d1", "doc_url": "https://docs/d1", "title": "Part 1", "slide_count": 200},
                    {"doc_id": "d2", "doc_url": "https://docs/d2", "title": "Part 2", "slide_count": 20},
                ],
            )),
        )
        resp = client.post(
            "/api/v1/study-guides/generate",
            json={"file_id": "f1"},
            headers={"Authorization": "Bearer tok"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["status"] == "created"
        assert len(body["parts"]) == 2

    def test_generate_async_and_job_polling(self, monkeypatch):
        async def fake_generate(file_id, oauth_token, on_progress=None):
            if on_progress:
                await on_progress("Explaining...", 50, 100)
            return GenerateResult(
                status="created",
                doc_id="d-async",
                doc_url="https://docs/d-async",
                title="Async Guide",
                message="Study guide created successfully!",
                slide_count=10,
                parts=[{"doc_id": "d-async", "doc_url": "https://docs/d-async", "title": "Async Guide", "slide_count": 10}],
            )

        monkeypatch.setattr("app.main.generate_study_guide", fake_generate)

        start = client.post(
            "/api/v1/study-guides/generate-async",
            json={"file_id": "f-async"},
            headers={"Authorization": "Bearer tok"},
        )
        assert start.status_code == 200
        job_id = start.json()["job_id"]

        # Poll until completed
        status_data = None
        for _ in range(20):
            poll = client.get(f"/api/v1/study-guides/jobs/{job_id}")
            assert poll.status_code == 200
            status_data = poll.json()
            if status_data["status"] == "completed":
                break
            time.sleep(0.02)

        assert status_data is not None
        assert status_data["status"] == "completed"
        assert status_data["progress"] == 100
        assert status_data["result"]["doc_id"] == "d-async"

    def test_unknown_job_returns_404(self):
        resp = client.get("/api/v1/study-guides/jobs/does-not-exist")
        assert resp.status_code == 404
