"""Phase 3 verification tests: FastEmbed + persistent ChromaDB indexing, idempotency, and smoke search."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from src.chunker import CHUNKS_OUTPUT_PATH
from src.indexer import (
    COLLECTION_NAME,
    EMBEDDING_MODEL_NAME,
    index_chunks,
    load_and_validate_chunks,
    smoke_search,
)


def _write_fixture_chunks(path: Path, chunks: list[dict]) -> None:
    path.write_text(
        "\n".join(json.dumps(c) for c in chunks) + "\n",
        encoding="utf-8",
    )


def test_production_chunks_schema_and_empty_index(tmp_path: Path) -> None:
    """Production judgment_chunks.jsonl passes schema validation and empty temp DB returns 0 hits."""
    chunks = load_and_validate_chunks(CHUNKS_OUTPUT_PATH)
    assert len(chunks) == 5179

    empty_chunks = tmp_path / "empty_chunks.jsonl"
    empty_chunks.write_text("", encoding="utf-8")
    summary = index_chunks(
        chunks_path=empty_chunks,
        chroma_dir=tmp_path / "empty_chroma_check",
    )
    assert summary["input_chunk_count"] == 0
    assert summary["stored_count"] == 0
    assert summary["ids_match"] is True
    assert (
        smoke_search(
            "Find passages explaining why the court refused a request to cancel bail.",
            chroma_dir=tmp_path / "empty_chroma_check",
        )
        == []
    )


def test_fixture_persistence_idempotency_stale_cleanup_and_smoke_search(tmp_path: Path) -> None:
    """Verify batch embedding, repeat-run upsert, stale deletion, fresh reopen, and smoke search."""
    fixture_chunks_path = tmp_path / "fixture_chunks.jsonl"
    fixture_chroma_dir = tmp_path / "fixture_chroma"

    initial_chunks = [
        {
            "chunk_id": "9101_c0000",
            "case_id": "9101",
            "chunk_index": 0,
            "page_or_para": "Para 4",
            "topic": "Bail cancellation",
            "text": (
                "The informant sought cancellation of bail alleging threats. However, the Court "
                "refused the request to cancel bail because no independent witness or complaint "
                "supported the allegation of misuse of liberty."
            ),
        },
        {
            "chunk_id": "9102_c0000",
            "case_id": "9102",
            "chunk_index": 0,
            "page_or_para": "Page 3, Para 9",
            "topic": "Bail cancellation",
            "text": (
                "The Court allowed the cancellation application after finding that the applicant "
                "violated bail conditions by intimidating prosecution witnesses."
            ),
        },
        {
            "chunk_id": "9103_c0000",
            "case_id": "9103",
            "chunk_index": 0,
            "page_or_para": "Para 6",
            "topic": "Anticipatory bail",
            "text": (
                "The applicant cooperated with the investigation under Section 41A Cr.P.C., "
                "and custodial interrogation was not shown to be necessary."
            ),
        },
    ]
    _write_fixture_chunks(fixture_chunks_path, initial_chunks)

    # Run 1
    s1 = index_chunks(
        chunks_path=fixture_chunks_path,
        chroma_dir=fixture_chroma_dir,
        batch_size=2,
    )
    assert s1["input_chunk_count"] == 3
    assert s1["stored_count"] == 3
    assert s1["ids_match"] is True

    # Run 2 (idempotent repeat run)
    s2 = index_chunks(
        chunks_path=fixture_chunks_path,
        chroma_dir=fixture_chroma_dir,
        batch_size=2,
    )
    assert s2["stored_count"] == 3
    assert s2["stale_deleted_count"] == 0
    assert s2["ids_match"] is True

    # Fresh-process reopen check
    reopen_code = (
        "import chromadb; "
        f"c = chromadb.PersistentClient(path={str(fixture_chroma_dir)!r}).get_collection({COLLECTION_NAME!r}); "
        "print(c.count())"
    )
    proc = subprocess.run(
        [sys.executable, "-c", reopen_code],
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(proc.stdout.strip()) == 3

    # Smoke search
    hits = smoke_search(
        "Find passages explaining why the court refused a request to cancel bail.",
        chroma_dir=fixture_chroma_dir,
        model_name=EMBEDDING_MODEL_NAME,
        top_k=3,
    )
    assert len(hits) == 3
    assert hits[0]["case_id"] == "9101"
    assert hits[0]["chunk_id"] == "9101_c0000"
    assert hits[0]["page_or_para"] == "Para 4"
    assert "refused the request to cancel bail" in hits[0]["excerpt"]

    # Run 3 (remove one chunk -> stale deletion reconciles stored IDs)
    _write_fixture_chunks(fixture_chunks_path, initial_chunks[:2])
    s3 = index_chunks(
        chunks_path=fixture_chunks_path,
        chroma_dir=fixture_chroma_dir,
        batch_size=2,
    )
    assert s3["input_chunk_count"] == 2
    assert s3["stored_count"] == 2
    assert s3["stale_deleted_count"] == 1
    assert s3["ids_match"] is True
