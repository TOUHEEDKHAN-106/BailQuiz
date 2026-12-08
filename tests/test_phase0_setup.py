"""Phase 0 verification tests: folders, package imports, and offline config."""

from __future__ import annotations

import importlib
from pathlib import Path

from src.config import (
    BASE_DIR,
    DATA_DIR,
    DOCS_DIR,
    TESTS_DIR,
    WORKBOOK_PATH,
    AppConfig,
)


def test_required_folders_and_preserved_files() -> None:
    """Verify project directories and existing documents/workbook exist."""
    for folder in (BASE_DIR / "src", DATA_DIR, DOCS_DIR, TESTS_DIR):
        assert folder.is_dir(), f"Missing directory: {folder}"

    assert WORKBOOK_PATH.is_file(), f"Missing workbook: {WORKBOOK_PATH}"
    for doc_name in (
        "problemStatement.md",
        "architecture.md",
        "implementation.md",
        "edgecases.md",
    ):
        assert (DOCS_DIR / doc_name).is_file(), f"Missing doc: {doc_name}"


def test_required_package_imports() -> None:
    """Verify free-stack dependencies import without API calls or model downloads."""
    modules = (
        "pandas",
        "openpyxl",
        "rank_bm25",
        "fastembed",
        "chromadb",
        "groq",
        "streamlit",
        "pytest",
        "dotenv",
    )
    for mod_name in modules:
        mod = importlib.import_module(mod_name)
        assert mod is not None


def test_config_loads_without_groq_key(monkeypatch) -> None:
    """Verify AppConfig works offline in mock mode when GROQ_API_KEY is unset."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("MOCK_LLM", raising=False)
    cfg = AppConfig.from_env()
    assert cfg.groq_api_key == ""
    assert cfg.mock_llm is True


def test_env_example_and_gitignore_present() -> None:
    """Verify .gitignore and .env.example protect secrets and leave key blank."""
    gitignore = (BASE_DIR / ".gitignore").read_text(encoding="utf-8")
    for pattern in (".env", ".venv/", "__pycache__/", ".pytest_cache/"):
        assert pattern in gitignore, f"Missing {pattern} in .gitignore"

    env_example = (BASE_DIR / ".env.example").read_text(encoding="utf-8")
    assert "GROQ_API_KEY=" in env_example
    for line in env_example.splitlines():
        if line.startswith("GROQ_API_KEY="):
            assert line == "GROQ_API_KEY="
