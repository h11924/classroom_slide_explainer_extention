"""
config.py
─────────
Central Pydantic Settings object.
All values are read from environment variables (or .env file).
Import `settings` anywhere in the app — no hardcoded magic numbers.
"""

import os
from pathlib import Path
from dotenv import load_dotenv
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load .env into os.environ (without overriding already-set env vars)
# Check both current directory and backend/.env so running from repo root works.
_BACKEND_ENV = Path(__file__).resolve().parent.parent / ".env"
if _BACKEND_ENV.exists():
    load_dotenv(_BACKEND_ENV, override=False)
load_dotenv(override=False)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(".env", str(_BACKEND_ENV)),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ── LLM ──────────────────────────────────────────────────────────
    gemini_api_key: str = ""
    openai_api_key: str = ""
    groq_api_key: str = ""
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


def sync_llm_env_keys(cfg: Settings) -> None:
    """Ensure API keys loaded by Pydantic Settings are visible to LiteLLM via os.environ."""
    key_map = {
        "GEMINI_API_KEY": cfg.gemini_api_key,
        "OPENAI_API_KEY": cfg.openai_api_key,
        "GROQ_API_KEY": cfg.groq_api_key,
    }
    for env_name, value in key_map.items():
        if value and not os.environ.get(env_name):
            os.environ[env_name] = value


# Single shared instance — import this everywhere
settings = Settings()
sync_llm_env_keys(settings)
