"""
config.py
─────────
Central Pydantic Settings object.
All values are read from environment variables (or .env file).
Import `settings` anywhere in the app — no hardcoded magic numbers.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── LLM ──────────────────────────────────────────────────────────
    gemini_api_key: str = ""
    primary_model: str = "gemini/gemini-1.5-flash-latest"
    fallback_model: str = "groq/llama-3.3-70b-versatile"

    # ── LangSmith ────────────────────────────────────────────────────
    langsmith_api_key: str = ""
    langsmith_tracing: bool = False
    langsmith_project: str = "classroom-slide-explainer"

    # ── Pipeline Limits ───────────────────────────────────────────────
    max_slides: int = 200
    slides_per_batch: int = 5
    png_dpi: int = 144


# Single shared instance — import this everywhere
settings = Settings()
