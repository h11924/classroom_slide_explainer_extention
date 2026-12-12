"""
tools/slide_explainer.py
─────────────────────────
TOOL 2 — Understand Slides with Hierarchical RAG + LiteLLM

What this does:
  • Takes the list of SlideData objects from pdf_reader.
  • Runs a 2-LEVEL HIERARCHICAL RAG pipeline:

      LEVEL 1 — Deck Overview & Topic Map
        → Sends condensed snippet of ALL slides (titles + first ~300 chars of text)
          to the LLM in ONE call to get a lecture-wide outline:
          course topic, section map (which slides cover which theme), key narrative.
        → This context is injected into every Level 2 batch call so each slide
          explanation understands the bigger picture it sits in.

      LEVEL 2 — Batched Slide Explanations (4–5 slides per LLM call)
        → Slides are grouped into batches of SLIDES_PER_BATCH.
        → For sparse slides (diagrams/scans) the PNG is passed as a vision input.
        → Each batch call returns structured JSON: plain_explanation,
          real_world_analogy, key_terms_formulas for EVERY slide in the batch.

      LEVEL 3 — Master Summary
        → Final call: synthesizes all slide explanations into a big-picture
          end-of-lecture summary + exam takeaways.

  • OUTPUT GUARDRAILS:
      → Verifies every slide 1..N has a non-empty explanation.
      → Retries just the missing batch once before failing gracefully.

Why LiteLLM?
  • Provides one unified interface across Gemini, OpenAI, Groq, Anthropic.
  • Automatic fallback: if the primary model rate-limits, LiteLLM transparently
    retries the same call on the fallback_model from settings.
  • Supports multimodal image inputs (PNG base64) for vision models.

Why batching (not one-call-per-slide)?
  • Free-tier Gemini rate limits allow ~15 RPM. Batching 5 slides per call
    means a 60-slide deck = 12 calls instead of 60 → stays within limits.
  • Slide context bleeds across slides in the same batch → better coherence.
"""

import asyncio
import base64
import inspect
import json
import os
from dataclasses import dataclass, field
from typing import Awaitable, Callable

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import litellm
from langsmith import traceable

litellm.drop_params = True

from app.config import settings, sync_llm_env_keys
from app.tools.pdf_reader import PDFReadResult, SlideData

ProgressCallback = Callable[[str, int, int], Awaitable[None] | None]


# ─────────────────────────────────────────────────────────────────────────────
# Output Data Models
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class SlideExplanation:
    slide_number: int
    plain_explanation: str      # Simple English, no jargon
    real_world_analogy: str     # "Think of it like..."
    key_terms_formulas: list[str]  # ["F = ma", "entropy", ...]


@dataclass
class DeckOverview:
    course_topic: str
    section_map: dict[str, str]   # e.g. {"Slides 1-5": "Intro to Thermodynamics"}
    key_narrative: str            # One paragraph big-picture summary


@dataclass
class MasterSummary:
    big_picture: str              # Synthesis paragraph
    exam_takeaways: list[str]     # Bullet points for revision


@dataclass
class ExplainSlidesResult:
    deck_overview: DeckOverview
    slide_explanations: list[SlideExplanation] = field(default_factory=list)
    master_summary: MasterSummary = None


class ExplainerError(Exception):
    """Raised when the LLM pipeline fails irrecoverably."""


# ─────────────────────────────────────────────────────────────────────────────
# Public Tool Function
# ─────────────────────────────────────────────────────────────────────────────

@traceable(name="explain_slides")
async def explain_slides(
    pdf_result: PDFReadResult,
    on_progress: ProgressCallback | None = None,
) -> ExplainSlidesResult:
    """
    TOOL: explain_slides
    ─────────────────────
    Runs the full 3-level hierarchical RAG pipeline on extracted slide data.

    Args:
        pdf_result:  Output of read_pdf_bytes() — slides with text & PNG bytes.
        on_progress: Optional callback(stage_message, completed_steps, total_steps).

    Returns:
        ExplainSlidesResult with deck overview, per-slide explanations, master summary.
    """
    slides = pdf_result.slides
    if not slides:
        raise ExplainerError("Cannot explain an empty slide deck.")

    batch_size = max(1, settings.slides_per_batch)
    total_batches = (len(slides) + batch_size - 1) // batch_size
    total_steps = total_batches + 2  # overview + batches + master summary

    await _emit_progress(on_progress, "Building lecture overview...", 0, total_steps)

    # ── Level 1: Deck Overview ────────────────────────────────────────────
    deck_overview = await _build_deck_overview(slides, pdf_result.pdf_title)
    await _emit_progress(on_progress, "Explaining slides...", 1, total_steps)

    # ── Level 2: Batched Slide Explanations ───────────────────────────────
    slide_explanations = await _explain_all_slides(
        slides, deck_overview, on_progress=on_progress, total_steps=total_steps
    )

    # ── Output Guardrail: verify completeness ─────────────────────────────
    slide_explanations = await _verify_completeness(
        slides, slide_explanations, deck_overview
    )

    await _emit_progress(
        on_progress, "Writing master summary...", 1 + total_batches, total_steps
    )

    # ── Level 3: Master Summary ───────────────────────────────────────────
    master_summary = await _build_master_summary(deck_overview, slide_explanations)
    await _emit_progress(on_progress, "Explanations ready", total_steps, total_steps)

    return ExplainSlidesResult(
        deck_overview=deck_overview,
        slide_explanations=slide_explanations,
        master_summary=master_summary,
    )

# ── Simple Explanation (explain_slides) ───────────────────────────────────────
# 1. Level 1 (`_build_deck_overview`): Sends a short snippet of every slide to
#    the AI in 1 call so it understands the big picture of the whole lecture.
# 2. Level 2 (`_explain_all_slides`): Explains slides in batches of 5 (to stay
#    within rate limits). For diagram/sparse slides, sends the slide PNG too.
#    Each slide gets: plain-English explanation, real-world analogy, key terms.
# 3. Guardrail (`_verify_completeness`): Checks no slide was skipped; retries
#    any missing slides once.
# 4. Level 3 (`_build_master_summary`): Writes the final exam summary + takeaways.


# ─────────────────────────────────────────────────────────────────────────────
# Level 1 — Deck Overview
# ─────────────────────────────────────────────────────────────────────────────

@traceable(name="build_deck_overview")
async def _build_deck_overview(slides: list[SlideData], title: str) -> DeckOverview:
    """One LLM call across all condensed slide snippets → lecture outline."""

    # Build condensed snippet: slide number + first 300 chars of text
    snippets = []
    for s in slides:
        snippet = s.clean_text[:300].replace("\n", " ").strip()
        snippets.append(f"[Slide {s.slide_number}] {snippet or '(visual/diagram slide)'}")

    all_snippets = "\n".join(snippets)

    prompt = f"""You are a university teaching assistant.
Below are condensed excerpts from every slide in a lecture titled: "{title}".

{all_snippets}

Respond with ONLY valid JSON in this exact format:
{{
  "course_topic": "<one-line topic of the whole lecture>",
  "section_map": {{
    "Slides 1-X": "<theme/section name>",
    "Slides X-Y": "<theme/section name>"
  }},
  "key_narrative": "<one paragraph connecting all sections together>"
}}"""

    response_text = await _llm_call(
        messages=[{"role": "user", "content": prompt}],
        label="deck_overview",
    )

    data = _parse_json(response_text, label="deck_overview")
    if not isinstance(data, dict):
        data = {}
    return DeckOverview(
        course_topic=data.get("course_topic") or title,
        section_map=data.get("section_map") if isinstance(data.get("section_map"), dict) else {},
        key_narrative=data.get("key_narrative", ""),
    )


# ─────────────────────────────────────────────────────────────────────────────
# Level 2 — Batched Slide Explanations
# ─────────────────────────────────────────────────────────────────────────────

@traceable(name="explain_all_slides")
async def _explain_all_slides(
    slides: list[SlideData],
    deck_overview: DeckOverview,
    on_progress: ProgressCallback | None = None,
    total_steps: int = 1,
) -> list[SlideExplanation]:
    """Split slides into batches, explain each batch, flatten results."""

    batch_size = max(1, settings.slides_per_batch)
    batches = [slides[i : i + batch_size] for i in range(0, len(slides), batch_size)]

    results: list[SlideExplanation] = []
    for idx, batch in enumerate(batches, start=1):
        batch_results = await _explain_batch(batch, deck_overview)
        results.extend(batch_results)
        await _emit_progress(
            on_progress,
            f"Explained slides {batch[0].slide_number}–{batch[-1].slide_number} (batch {idx}/{len(batches)})",
            1 + idx,
            total_steps,
        )

    return results


@traceable(name="explain_batch")
async def _explain_batch(
    batch: list[SlideData], deck_overview: DeckOverview
) -> list[SlideExplanation]:
    """One LLM call for a batch of 4–5 slides."""

    slide_context = "\n\n".join(
        f"<slide id=\"{s.slide_number}\">\n{s.clean_text or '(no text — visual/diagram slide)'}\n</slide>"
        for s in batch
    )
    slide_ids = [s.slide_number for s in batch]

    # Ask for a JSON object wrapping "slides" so response_format={"type": "json_object"}
    # works uniformly across Gemini, OpenAI, and Groq.
    system_prompt = f"""You are an expert university tutor explaining slides to a struggling student.
Lecture topic: {deck_overview.course_topic}
Lecture outline: {deck_overview.key_narrative}

For each slide provided, give a clear, simple explanation. Use plain English.
Respond ONLY with valid JSON in this exact object format:
{{
  "slides": [
    {{
      "slide_number": <number>,
      "plain_explanation": "<simple 2-4 sentence explanation a 16-year-old can understand>",
      "real_world_analogy": "<one sentence: 'Think of it like...'>",
      "key_terms_formulas": ["<term or formula>", ...]
    }}
  ]
}}"""

    # Build message content — add PNG images for sparse (visual) slides
    user_content: list[dict] = [
        {"type": "text", "text": f"Explain these slides:\n\n{slide_context}"}
    ]

    for s in batch:
        if s.is_sparse and s.png_bytes:
            b64 = base64.b64encode(s.png_bytes).decode("utf-8")
            user_content.append({
                "type": "image_url",
                "image_url": {"url": f"data:image/png;base64,{b64}"},
            })
            user_content.append({
                "type": "text",
                "text": f"(Above image is Slide {s.slide_number} — it is mostly visual/diagram.)",
            })

    response_text = await _llm_call(
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
        label=f"batch_{slide_ids[0]}-{slide_ids[-1]}",
    )

    data = _parse_json(response_text, label=f"batch_{slide_ids}")
    items = _extract_slide_items(data)

    explanations = []
    for item in items:
        if not isinstance(item, dict):
            continue
        raw_terms = item.get("key_terms_formulas") or []
        terms = [str(t) for t in raw_terms] if isinstance(raw_terms, list) else [str(raw_terms)]
        explanations.append(SlideExplanation(
            slide_number=int(item.get("slide_number", 0)),
            plain_explanation=str(item.get("plain_explanation", "")).strip(),
            real_world_analogy=str(item.get("real_world_analogy", "")).strip(),
            key_terms_formulas=terms,
        ))
    return explanations


def _extract_slide_items(data: dict | list) -> list:
    """Normalize either a raw list `[...]` or wrapped dict `{"slides": [...]}`."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("slides", "explanations", "items", "results"):
            val = data.get(key)
            if isinstance(val, list):
                return val
        for val in data.values():
            if isinstance(val, list):
                return val
    return []


# ─────────────────────────────────────────────────────────────────────────────
# Output Guardrail — Completeness Check
# ─────────────────────────────────────────────────────────────────────────────

async def _verify_completeness(
    slides: list[SlideData],
    explanations: list[SlideExplanation],
    deck_overview: DeckOverview,
) -> list[SlideExplanation]:
    """
    Check every slide 1..N has a non-empty explanation.
    If slides are missing, retry just the missing slides ONCE (in batches).
    """
    explained_ids = {e.slide_number for e in explanations if e.plain_explanation}
    all_ids = {s.slide_number for s in slides}
    missing_ids = all_ids - explained_ids

    if not missing_ids:
        explanations_sorted = sorted(explanations, key=lambda x: x.slide_number)
        return explanations_sorted

    missing_slides = [s for s in slides if s.slide_number in missing_ids]
    batch_size = max(1, settings.slides_per_batch)
    retry_results: list[SlideExplanation] = []
    for i in range(0, len(missing_slides), batch_size):
        chunk = missing_slides[i : i + batch_size]
        retry_results.extend(await _explain_batch(chunk, deck_overview))

    # Merge retried results
    retry_map = {e.slide_number: e for e in retry_results}
    merged = []
    for e in explanations:
        if e.slide_number in retry_map and not e.plain_explanation:
            merged.append(retry_map[e.slide_number])
        else:
            merged.append(e)
    existing_ids = {e.slide_number for e in merged}
    for e in retry_results:
        if e.slide_number not in existing_ids:
            merged.append(e)

    merged.sort(key=lambda x: x.slide_number)
    return merged


# ─────────────────────────────────────────────────────────────────────────────
# Level 3 — Master Summary
# ─────────────────────────────────────────────────────────────────────────────

@traceable(name="build_master_summary")
async def _build_master_summary(
    deck_overview: DeckOverview,
    explanations: list[SlideExplanation],
) -> MasterSummary:
    """Final LLM call: synthesize everything into exam-ready summary."""

    all_explanations = "\n".join(
        f"Slide {e.slide_number}: {e.plain_explanation}"
        for e in explanations
    )

    prompt = f"""You are a university tutor writing the closing summary of a lecture.

Lecture topic: {deck_overview.course_topic}
Big-picture narrative: {deck_overview.key_narrative}

Individual slide summaries:
{all_explanations}

Write a final summary for students to review before an exam.
Respond ONLY with valid JSON:
{{
  "big_picture": "<2-3 paragraph synthesis of the entire lecture>",
  "exam_takeaways": [
    "<key point students must remember>",
    ...
  ]
}}"""

    response_text = await _llm_call(
        messages=[{"role": "user", "content": prompt}],
        label="master_summary",
    )

    data = _parse_json(response_text, label="master_summary")
    if not isinstance(data, dict):
        data = {}
    takeaways = data.get("exam_takeaways") or []
    return MasterSummary(
        big_picture=data.get("big_picture", ""),
        exam_takeaways=[str(t) for t in takeaways] if isinstance(takeaways, list) else [str(takeaways)],
    )


# ─────────────────────────────────────────────────────────────────────────────
# LiteLLM Gateway (Primary + Automatic Fallback)
# ─────────────────────────────────────────────────────────────────────────────

async def _llm_call(messages: list[dict], label: str = "") -> str:
    """
    Call LiteLLM with the primary model; fall back to fallback_model on 429/5xx.
    Returns the raw text content of the first response choice.
    """
    sync_llm_env_keys(settings)
    models_to_try = [m for m in (settings.primary_model, settings.fallback_model) if m]

    for attempt, model in enumerate(models_to_try):
        try:
            response = await litellm.acompletion(
                model=model,
                messages=messages,
                temperature=0.3,          # Lower = more grounded, less hallucination
                max_tokens=4096,
                response_format={"type": "json_object"},  # Force JSON output
            )
            return response.choices[0].message.content or ""
        except litellm.RateLimitError as e:
            if attempt < len(models_to_try) - 1:
                continue
            raise ExplainerError(f"All models rate-limited for '{label}': {e}") from e
        except litellm.ServiceUnavailableError as e:
            if attempt < len(models_to_try) - 1:
                await asyncio.sleep(2)  # Brief pause before fallback
                continue
            raise ExplainerError(f"All models unavailable for '{label}': {e}") from e
        except Exception as e:
            raise ExplainerError(f"LLM call failed for '{label}': {e}") from e

    raise ExplainerError(f"No model succeeded for '{label}'")


def _parse_json(text: str, label: str = "") -> dict | list:
    """Parse JSON from LLM response, handling markdown code fences."""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = cleaned.split("\n", 1)[-1]  # Drop first line (```json)
        cleaned = cleaned.rsplit("```", 1)[0]  # Drop trailing ```

    try:
        return json.loads(cleaned)
    except json.JSONDecodeError as e:
        raise ExplainerError(
            f"LLM returned invalid JSON for '{label}': {e}\nRaw: {text[:300]}"
        ) from e


async def _emit_progress(
    on_progress: ProgressCallback | None,
    message: str,
    completed: int,
    total: int,
) -> None:
    """Invoke optional sync or async progress callback safely."""
    if on_progress is None:
        return
    res = on_progress(message, completed, total)
    if inspect.isawaitable(res):
        await res
