"""Phase 1.1 verification tests: row preservation, IDs, unknown flags, redaction, and idempotency."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd
import pytest

from src.config import WORKBOOK_PATH
from src.data_cleaner import (
    REQUIRED_COLUMNS,
    clean_candidate_dataset,
    redact_names,
)


def _read_jsonl(path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


def test_real_workbook_row_preservation_and_leading_zeros(tmp_path: Path) -> None:
    """All 378 rows are preserved in order with leading-zero IDs like '0007'."""
    manifest = clean_candidate_dataset(
        workbook_path=WORKBOOK_PATH,
        output_dir=tmp_path,
    )
    assert manifest["total_input_rows"] == 378
    assert manifest["total_output_records"] == 378
    assert manifest["verified_ready_count"] + manifest["flagged_for_review_count"] == 378
    assert manifest["verified_ready_count"] == 0

    records = _read_jsonl(tmp_path / "candidate_cases.jsonl")
    assert len(records) == 378
    assert [r["source_row_index"] for r in records] == list(range(1, 379))

    case_0007 = next((r for r in records if r["case_id"] == "0007"), None)
    assert case_0007 is not None
    assert case_0007["neutral_label"] == "Case 0007"
    assert case_0007["verified_ready"] is False
    assert case_0007["quiz_ready"] is False
    assert "accused_name" not in case_0007


def test_unknown_boolean_values_kept_distinct_from_false(tmp_path: Path) -> None:
    """Unknown or missing tri-state/boolean values must not be coerced to False."""
    manifest = clean_candidate_dataset(
        workbook_path=WORKBOOK_PATH,
        output_dir=tmp_path,
    )
    assert manifest["total_output_records"] == 378
    records = _read_jsonl(tmp_path / "candidate_cases.jsonl")

    prior_values = {r["prior_cases"] for r in records}
    assert "Unknown" in prior_values
    assert True in prior_values
    assert False in prior_values


def test_redaction_replaces_accused_name_and_aliases() -> None:
    """Accused names and aliases are scrubbed to 'the applicant'."""
    text = "Rohan Sharma alias Rocky applied for anticipatory bail after FIR against Rocky."
    redacted, ok = redact_names(text, "Rohan Sharma alias Rocky")
    assert ok is True
    assert redacted is not None
    assert "Rohan" not in redacted
    assert "Sharma" not in redacted
    assert "Rocky" not in redacted
    assert "the applicant" in redacted


def test_repeat_runs_produce_identical_records_without_duplicates(tmp_path: Path) -> None:
    """Running the cleaner twice produces byte-identical output and no duplicates."""
    clean_candidate_dataset(workbook_path=WORKBOOK_PATH, output_dir=tmp_path)
    first_bytes = (tmp_path / "candidate_cases.jsonl").read_bytes()

    clean_candidate_dataset(workbook_path=WORKBOOK_PATH, output_dir=tmp_path)
    second_bytes = (tmp_path / "candidate_cases.jsonl").read_bytes()

    assert first_bytes == second_bytes
    records = _read_jsonl(tmp_path / "candidate_cases.jsonl")
    assert len(records) == 378


def test_missing_workbook_and_missing_columns_fail_fast(tmp_path: Path) -> None:
    """BQ-EC-002: Missing workbook or required column raises explicit error."""
    with pytest.raises(FileNotFoundError):
        clean_candidate_dataset(
            workbook_path=tmp_path / "does_not_exist.xlsx",
            output_dir=tmp_path,
        )

    bad_xlsx = tmp_path / "bad.xlsx"
    pd.DataFrame({"case_id": ["0001"]}).to_excel(bad_xlsx, index=False)
    with pytest.raises(ValueError, match="Missing required columns"):
        clean_candidate_dataset(workbook_path=bad_xlsx, output_dir=tmp_path)


def test_blank_duplicate_ids_and_conflicting_cancellation_flagged(tmp_path: Path) -> None:
    """BQ-EC-003 & BQ-EC-005: Blank/duplicate IDs and conflicting outcomes are flagged."""
    rows = []
    for idx, cid in enumerate(["0007", "0007", ""], start=1):
        row = {col: "" for col in REQUIRED_COLUMNS}
        row.update(
            {
                "case_id": cid,
                "case_title": f"Case {idx}",
                "court": "High Court",
                "date": "2024-01-15",
                "judge": "J. Doe",
                "ipc_sections": "['420']",
                "bail_type": "Regular",
                "bail_cancellation_case": "True",
                "landmark_case": "False",
                "accused_name": "Sample Person",
                "prior_cases": "Unknown",
                "bail_outcome": "Rejected",
                "bail_outcome_label_detailed": "Bail granted; cancellation dismissed",
                "crime_type": "Fraud or Cheating",
                "facts": "Sample Person sought relief.",
                "legal_issues": "Whether bail should be cancelled.",
                "judgment_reason": "No misuse of liberty shown.",
                "summary": "Cancellation application dismissed.",
                "parity_argument_used": "False",
                "legal_principles_discussed": "[]",
                "region": "Delhi",
                "source_filename": f"FILE000{idx}.PDF",
                "special_laws": "",
            }
        )
        rows.append(row)

    sample_xlsx = tmp_path / "sample.xlsx"
    pd.DataFrame(rows).to_excel(sample_xlsx, index=False)

    manifest = clean_candidate_dataset(workbook_path=sample_xlsx, output_dir=tmp_path)
    assert manifest["total_input_rows"] == 3
    assert manifest["total_output_records"] == 3
    assert manifest["flagged_for_review_count"] == 3

    records = _read_jsonl(tmp_path / "candidate_cases.jsonl")
    assert records[0]["case_id"] == "0007"
    assert records[0]["review_status"] == "needs_review_conflicting_outcome"
    assert "duplicate_case_id" in records[1]["review_flags"]
    assert records[1]["review_status"] == "flagged_id_issue"
    assert "missing_case_id" in records[2]["review_flags"]
    assert records[2]["review_status"] == "flagged_id_issue"
