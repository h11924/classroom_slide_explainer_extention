"""Unit tests for app.tools.slide_explainer."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import litellm
import pytest

from app.config import settings
from app.tools.pdf_reader import PDFReadResult, SlideData
from app.tools.slide_explainer import (
    ExplainerError,
    explain_slides,
)


def _make_pdf_result(num_slides: int = 3, sparse_indices: set[int] | None = None) -> PDFReadResult:
    sparse_indices = sparse_indices or set()
    slides = []
    for i in range(1, num_slides + 1):
        is_sparse = i in sparse_indices
        text = "Diagram" if is_sparse else f"Slide {i}: Detailed lecture content about neural networks and backpropagation."
        slides.append(
            SlideData(
                slide_number=i,
                raw_text=text,
                clean_text=text,
                png_bytes=b"\x89PNG\r\n\x1a\nfake-png",
                is_sparse=is_sparse,
                char_count=len(text),
            )
        )
    return PDFReadResult(slides=slides, total_slides=num_slides, pdf_title="Deep Learning 101")


def _msg_resp(payload: str):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=payload))])


class TestExplainSlides:

    async def test_empty_slides_raises_error(self):
        empty = PDFReadResult(slides=[], total_slides=0, pdf_title="Empty")
        with pytest.raises(ExplainerError, match="empty"):
            await explain_slides(empty)

    async def test_full_pipeline_wrapped_json_and_sparse_vision(self, monkeypatch):
        monkeypatch.setattr(settings, "slides_per_batch", 2)
        captured_calls = []
        progress_events = []

        async def fake_acompletion(**kwargs):
            captured_calls.append(kwargs)
            messages = kwargs["messages"]
            joined = json.dumps(messages)
            if "section_map" in joined:
                return _msg_resp(json.dumps({
                    "course_topic": "Deep Learning",
                    "section_map": {"Slides 1-3": "Neural Nets"},
                    "key_narrative": "Covers perceptrons to backprop.",
                }))
            if "exam_takeaways" in joined:
                return _msg_resp(json.dumps({
                    "big_picture": "Neural networks learn weights via gradient descent.",
                    "exam_takeaways": ["Backprop applies chain rule.", "Activation adds non-linearity."],
                }))
            # Batch call: extract slide numbers mentioned in text
            import re
            ids = [int(x) for x in re.findall(r'<slide id=\\"(\d+)\\">', joined)]
            return _msg_resp(json.dumps({
                "slides": [
                    {
                        "slide_number": sid,
                        "plain_explanation": f"Plain explanation for slide {sid}.",
                        "real_world_analogy": f"Analogy for slide {sid}.",
                        "key_terms_formulas": [f"Term {sid}"],
                    }
                    for sid in ids
                ]
            }))

        with patch("app.tools.slide_explainer.litellm.acompletion", side_effect=fake_acompletion):
            result = await explain_slides(
                _make_pdf_result(num_slides=3, sparse_indices={2}),
                on_progress=lambda msg, done, total: progress_events.append((msg, done, total)),
            )

        assert result.deck_overview.course_topic == "Deep Learning"
        assert [e.slide_number for e in result.slide_explanations] == [1, 2, 3]
        assert result.master_summary.big_picture.startswith("Neural networks")
        assert len(progress_events) >= 4

        # Verify slide 2 (sparse) attached an image_url block, and slide 3 (batch 2, rich) did not
        batch1_user_content = captured_calls[1]["messages"][1]["content"]
        batch2_user_content = captured_calls[2]["messages"][1]["content"]
        assert any(part.get("type") == "image_url" for part in batch1_user_content)
        assert not any(part.get("type") == "image_url" for part in batch2_user_content)

    async def test_supports_fenced_json_array_and_completeness_retry(self, monkeypatch):
        monkeypatch.setattr(settings, "slides_per_batch", 5)
        batch_attempts = 0

        async def fake_acompletion(**kwargs):
            nonlocal batch_attempts
            joined = json.dumps(kwargs["messages"])
            if "section_map" in joined:
                return _msg_resp('```json\n{"course_topic":"Topic","section_map":{},"key_narrative":"Nav"}\n```')
            if "exam_takeaways" in joined:
                return _msg_resp('{"big_picture":"Big","exam_takeaways":["One"]}')
            batch_attempts += 1
            if batch_attempts == 1:
                # Deliberately omit slide 2 to trigger _verify_completeness retry
                return _msg_resp('```json\n[{"slide_number":1,"plain_explanation":"Exp 1","real_world_analogy":"A1","key_terms_formulas":[]}]\n```')
            return _msg_resp('{"slides":[{"slide_number":2,"plain_explanation":"Exp 2","real_world_analogy":"A2","key_terms_formulas":["K2"]}]}')

        with patch("app.tools.slide_explainer.litellm.acompletion", side_effect=fake_acompletion):
            result = await explain_slides(_make_pdf_result(num_slides=2))

        assert batch_attempts == 2
        assert [e.slide_number for e in result.slide_explanations] == [1, 2]
        assert result.slide_explanations[1].plain_explanation == "Exp 2"

    async def test_rate_limit_falls_back_to_fallback_model(self, monkeypatch):
        monkeypatch.setattr(settings, "primary_model", "gemini/primary-test")
        monkeypatch.setattr(settings, "fallback_model", "groq/fallback-test")
        models_called = []

        async def fake_acompletion(**kwargs):
            models_called.append(kwargs["model"])
            if kwargs["model"] == "gemini/primary-test":
                raise litellm.RateLimitError(
                    message="429", llm_provider="gemini", model="gemini/primary-test"
                )
            joined = json.dumps(kwargs["messages"])
            if "section_map" in joined:
                return _msg_resp('{"course_topic":"T","section_map":{},"key_narrative":"K"}')
            if "exam_takeaways" in joined:
                return _msg_resp('{"big_picture":"B","exam_takeaways":["E"]}')
            return _msg_resp('{"slides":[{"slide_number":1,"plain_explanation":"Ok","real_world_analogy":"A","key_terms_formulas":[]}]}')

        with patch("app.tools.slide_explainer.litellm.acompletion", side_effect=fake_acompletion):
            result = await explain_slides(_make_pdf_result(num_slides=1))

        assert "gemini/primary-test" in models_called
        assert "groq/fallback-test" in models_called
        assert result.slide_explanations[0].plain_explanation == "Ok"

    async def test_all_models_rate_limited_raises_explainer_error(self):
        async def always_429(**kwargs):
            raise litellm.RateLimitError(
                message="429", llm_provider="gemini", model=kwargs["model"]
            )

        with patch("app.tools.slide_explainer.litellm.acompletion", side_effect=always_429):
            with pytest.raises(ExplainerError, match="rate-limited"):
                await explain_slides(_make_pdf_result(num_slides=1))

    async def test_invalid_json_raises_explainer_error(self):
        async def bad_json(**kwargs):
            return _msg_resp("not valid json {{{")

        with patch("app.tools.slide_explainer.litellm.acompletion", side_effect=bad_json):
            with pytest.raises(ExplainerError, match="invalid JSON"):
                await explain_slides(_make_pdf_result(num_slides=1))
