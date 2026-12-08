"""Phase 2 verification tests: paragraph grouping, oversized splits, references, and repeat runs."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from src.chunker import (
    MAX_CHUNK_CHARS,
    SENTENCE_OVERLAP,
    VerifiedParagraph,
    build_judgment_chunks,
    chunk_judgment_paragraphs,
    parse_verified_judgment_text,
)
from src.data_cleaner import CANDIDATE_RECORDS_PATH


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_paragraph_grouping_and_reference_range() -> None:
    """Consecutive short paragraphs group in order with a page_or_para range."""
    paragraphs = [
        VerifiedParagraph("Para 1", "The complainant alleged misconduct by the applicant."),
        VerifiedParagraph("Para 2", "Counsel for the applicant submitted that custody is unnecessary."),
        VerifiedParagraph("Para 3", "The Court refused the cancellation request for lack of misuse."),
    ]
    chunks = chunk_judgment_paragraphs(
        case_id="0007",
        paragraphs=paragraphs,
        topic="Bail cancellation",
        max_chunk_chars=MAX_CHUNK_CHARS,
    )
    assert len(chunks) == 1
    assert chunks[0]["chunk_id"] == "0007_c0000"
    assert chunks[0]["case_id"] == "0007"
    assert chunks[0]["chunk_index"] == 0
    assert chunks[0]["page_or_para"] == "Para 1-3"
    assert "alleged" in chunks[0]["text"]
    assert "refused" in chunks[0]["text"]


def test_oversized_paragraph_splits_at_sentences_with_overlap_and_retains_ref() -> None:
    """Oversized paragraph splits on sentences with overlap and keeps original page_or_para."""
    s1 = "The prosecution alleged that the applicant failed to cooperate during investigation."
    s2 = "Defence counsel contended that the applicant appeared on every Sec. 41A notice."
    s3 = "This Court examined the case diary and noted that custodial interrogation was not sought."
    s4 = "Accordingly, the Court refused the request to cancel anticipatory bail."
    long_text = " ".join([s1, s2, s3, s4])

    chunks = chunk_judgment_paragraphs(
        case_id="0015",
        paragraphs=[VerifiedParagraph("Page 4, Para 11", long_text)],
        topic="Bail cancellation",
        max_chunk_chars=180,
        sentence_overlap=SENTENCE_OVERLAP,
    )
    assert len(chunks) >= 2
    for idx, ch in enumerate(chunks):
        assert ch["chunk_id"] == f"0015_c{idx:04d}"
        assert ch["page_or_para"] == "Page 4, Para 11"
    # Verify 1-sentence overlap between adjacent split chunks
    assert s2 in chunks[0]["text"] and s2 in chunks[1]["text"]
    assert "alleged" in chunks[0]["text"]
    assert "refused" in chunks[-1]["text"]


def test_empty_blocks_skipped_and_missing_reference_rejected() -> None:
    """BQ-EC-008 & BQ-EC-010: Empty blocks skip cleanly; missing references raise ValueError."""
    parsed = parse_verified_judgment_text(
        "[Para 1] First verified paragraph.\n\n   \n\n[Para 2]   \n\n[Para 3] Second verified paragraph."
    )
    assert [p.page_or_para for p in parsed] == ["Para 1", "Para 3"]

    with pytest.raises(ValueError, match="page_or_para"):
        parse_verified_judgment_text("Paragraph text with no source location marker.")


def test_synthetic_fixture_case_separation_and_repeat_runs(tmp_path: Path) -> None:
    """Synthetic verified fixture tests case separation, eligibility, and idempotent reruns."""
    judgments_dir = tmp_path / "verified_judgments"
    judgments_dir.mkdir()
    (judgments_dir / "SYNTH001.txt").write_text(
        "[Para 1] The applicant sought anticipatory bail.\n\n"
        "[Para 2] The Court granted pre-arrest protection.",
        encoding="utf-8",
    )
    (judgments_dir / "SYNTH002.txt").write_text(
        "[Page 2, Para 5] The State sought cancellation.\n\n"
        "[Page 3, Para 8] The Court refused the cancellation request.",
        encoding="utf-8",
    )

    candidates_path = tmp_path / "candidate_cases.jsonl"
    fixture_rows = [
        {
            "case_id": "9001",
            "bail_type": "Anticipatory",
            "bail_cancellation_case": False,
            "source_filename": "SYNTH001.PDF",
            "verified_ready": True,
            "review_status": "verified_ready",
            "summary_redacted": "Summary text must never be chunked.",
        },
        {
            "case_id": "9002",
            "bail_type": "Regular",
            "bail_cancellation_case": True,
            "source_filename": "SYNTH002.PDF",
            "verified_ready": True,
            "review_status": "verified_ready",
            "summary_redacted": "Summary text must never be chunked.",
        },
        {
            "case_id": "9003",
            "bail_type": "Anticipatory",
            "bail_cancellation_case": False,
            "source_filename": "MISSING.PDF",
            "verified_ready": False,
            "review_status": "needs_review_missing_judgment",
            "summary_redacted": "Unverified summary should be skipped.",
        },
    ]
    candidates_path.write_text(
        "\n".join(json.dumps(r) for r in fixture_rows) + "\n",
        encoding="utf-8",
    )

    out_chunks = tmp_path / "judgment_chunks.jsonl"
    out_manifest = tmp_path / "chunking_manifest.json"

    m1 = build_judgment_chunks(
        candidate_records_path=candidates_path,
        verified_judgments_dir=judgments_dir,
        output_path=out_chunks,
        manifest_path=out_manifest,
    )
    first_bytes = out_chunks.read_bytes()

    m2 = build_judgment_chunks(
        candidate_records_path=candidates_path,
        verified_judgments_dir=judgments_dir,
        output_path=out_chunks,
        manifest_path=out_manifest,
    )
    second_bytes = out_chunks.read_bytes()

    assert first_bytes == second_bytes
    assert m1["eligible_case_count"] == 2
    assert m1["skipped_case_count"] == 1
    assert m2["total_chunks"] == m1["total_chunks"]

    chunks = _read_jsonl(out_chunks)
    assert all("Summary text must never be chunked" not in c["text"] for c in chunks)
    assert {c["case_id"] for c in chunks} == {"9001", "9002"}
    c_9002 = [c for c in chunks if c["case_id"] == "9002"]
    assert c_9002[0]["page_or_para"] == "Page 2, Para 5 - Page 3, Para 8"


def test_production_candidate_dataset_excludes_unverified_summaries(tmp_path: Path) -> None:
    """Only verified_ready judgments with verified files are chunked; unverified rows stay excluded."""
    out_chunks = tmp_path / "judgment_chunks.jsonl"
    out_manifest = tmp_path / "chunking_manifest.json"

    manifest = build_judgment_chunks(
        candidate_records_path=CANDIDATE_RECORDS_PATH,
        output_path=out_chunks,
        manifest_path=out_manifest,
    )
    assert manifest["total_candidate_cases"] == 378
    assert manifest["eligible_case_count"] + manifest["skipped_case_count"] == 378
    assert manifest["eligible_case_count"] == 288
    assert manifest["skipped_case_count"] == 90
    assert manifest["total_chunks"] == 5179
    chunks = _read_jsonl(out_chunks)
    assert len(chunks) == 5179
