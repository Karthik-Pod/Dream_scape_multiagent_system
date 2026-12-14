"""Runtime settings, read once from the environment (and .env if present)."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _load_dotenv() -> None:
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:
        return
    # Look for .env from where the command is run, not from where this package is installed.
    load_dotenv(find_dotenv(usecwd=True))


@dataclass(frozen=True)
class Settings:
    groq_api_key: str = ""
    gemini_api_key: str = ""
    groq_models: dict[str, str] = field(default_factory=dict)
    gemini_models: dict[str, str] = field(default_factory=dict)
    groq_requests_per_minute: int = 0
    output_dir: Path = Path("runs")
    models_dir: Path = Path("models")
    image_backend: str = "auto"

    @classmethod
    def from_env(cls) -> Settings:
        _load_dotenv()
        env = os.environ.get
        return cls(
            groq_api_key=env("GROQ_API_KEY", ""),
            gemini_api_key=env("GEMINI_API_KEY", ""),
            groq_models={
                "smart": env("GROQ_SMART_MODEL", "openai/gpt-oss-120b"),
                "fast": env("GROQ_FAST_MODEL", "openai/gpt-oss-20b"),
            },
            groq_requests_per_minute=int(env("GROQ_REQUESTS_PER_MINUTE", "10")),
            gemini_models={
                "smart": env("GEMINI_SMART_MODEL", "gemini-3.5-flash"),
                "fast": env("GEMINI_FAST_MODEL", "gemini-3.1-flash-lite"),
            },
            output_dir=Path(env("DREAMSCAPE_OUTPUT_DIR", "runs")),
            models_dir=Path(env("DREAMSCAPE_MODELS_DIR", "models")),
            image_backend=env("DREAMSCAPE_IMAGE_BACKEND", "auto"),
        )
