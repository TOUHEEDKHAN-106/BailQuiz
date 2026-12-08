"""Central configuration and secret handling for BailQuiz."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DOCS_DIR = BASE_DIR / "docs"
TESTS_DIR = BASE_DIR / "tests"

WORKBOOK_PATH = DATA_DIR / "BailQuiz_Project_Dataset.xlsx"

SUPPORTED_TOPICS: tuple[str, ...] = (
    "Anticipatory bail",
    "Bail cancellation",
)


def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class AppConfig:
    """Runtime settings loaded from environment variables."""

    groq_api_key: str
    mock_llm: bool
    groq_model: str
    groq_temperature: float
    groq_max_completion_tokens: int
    groq_reasoning_effort: str
    groq_timeout_seconds: float = 25.0
    groq_max_retries: int = 2

    @classmethod
    def from_env(cls, use_dotenv: bool = False) -> "AppConfig":
        """Load configuration without requiring a Groq key in mock mode."""
        if use_dotenv:
            load_dotenv(BASE_DIR / ".env", override=False)

        api_key = os.getenv("GROQ_API_KEY", "").strip()
        mock_llm = _env_flag("MOCK_LLM", default=not bool(api_key))
        groq_model = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
        groq_temperature = float(os.getenv("GROQ_TEMPERATURE", "0.2"))
        groq_max_completion_tokens = int(os.getenv("GROQ_MAX_COMPLETION_TOKENS", "500"))
        groq_reasoning_effort = os.getenv("GROQ_REASONING_EFFORT", "low").strip()
        groq_timeout_seconds = float(os.getenv("GROQ_TIMEOUT_SECONDS", "25.0"))
        groq_max_retries = int(os.getenv("GROQ_MAX_RETRIES", "2"))
        return cls(
            groq_api_key=api_key,
            mock_llm=mock_llm,
            groq_model=groq_model,
            groq_temperature=groq_temperature,
            groq_max_completion_tokens=groq_max_completion_tokens,
            groq_reasoning_effort=groq_reasoning_effort,
            groq_timeout_seconds=groq_timeout_seconds,
            groq_max_retries=groq_max_retries,
        )
