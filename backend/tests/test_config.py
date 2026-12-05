"""
tests/test_config.py
─────────────────────
Unit tests for  app.config

What we test here (in simple language):
  ✅ max_slides default is 200
  ✅ slides_per_batch default is 5
  ✅ png_dpi default is 144
  ✅ Setting MAX_SLIDES env var changes max_slides
"""

import os
import pytest
from app.config import Settings


class TestConfigDefaults:

    def test_max_slides_default_is_200(self):
        """max_slides should default to 200 (we changed it from 60)."""
        s = Settings()
        assert s.max_slides == 200

    def test_slides_per_batch_default_is_5(self):
        """slides_per_batch should default to 5."""
        s = Settings()
        assert s.slides_per_batch == 5

    def test_png_dpi_default_is_144(self):
        """png_dpi should default to 144 (2× standard 72 DPI)."""
        s = Settings()
        assert s.png_dpi == 144

    def test_max_slides_respects_env_variable(self, monkeypatch):
        """If MAX_SLIDES=100 is set in the environment, max_slides should be 100."""
        monkeypatch.setenv("MAX_SLIDES", "100")
        s = Settings()
        assert s.max_slides == 100

    def test_max_slides_env_variable_overrides_default(self, monkeypatch):
        """Environment variable should always beat the hardcoded default."""
        monkeypatch.setenv("MAX_SLIDES", "50")
        s = Settings()
        assert s.max_slides == 50
        assert s.max_slides != 200   # make sure the default is NOT used
