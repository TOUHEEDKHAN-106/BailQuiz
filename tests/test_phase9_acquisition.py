"""Phase 9 verification tests: PDF acquisition, extraction, verification, redaction, and populated retrieval."""

from __future__ import annotations

import json
from pathlib import Path

import pandas as pd

from src.acquisition import (
    ACQUISITION_MANIFEST_PATH,
    VERIFICATION_MANIFEST_PATH,
    _verify_cancellation_outcome_from_text,
    _verify_metadata_authenticity,
    acquire_and_verify_judgments,
)
from src.data_cleaner import REQUIRED_COLUMNS
from src.indexer import CHROMA_DIR, INDEX_MANIFEST_FILENAME
from src.retriever import retrieve_case_passages


def test_production_acquisition_and_indexed_counts() -> None:
    """Verify exact observed counts across Phases 1-3 & 9 without assuming all 378 passed."""
    acq = json.loads(ACQUISITION_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert acq["total_candidates"] == 378
    assert acq["located_pdfs"] == 378
    assert acq["missing_pdfs"] == 0
    assert acq["extracted_ok"] == 378
    assert acq["extraction_errors"] == 0
    assert acq["verified_ready_count"] == 288
    assert acq["verified_anticipatory_count"] == 228
    assert acq["verified_cancellation_count"] == 60
    assert sum(acq["rejected_counts"].values()) == 90

    ver_manifest = json.loads(VERIFICATION_MANIFEST_PATH.read_text(encoding="utf-8"))
    assert len(ver_manifest) == 378

    idx_manifest = json.loads((CHROMA_DIR / INDEX_MANIFEST_FILENAME).read_text(encoding="utf-8"))
    assert idx_manifest["input_chunk_count"] == 5179
    assert idx_manifest["stored_count"] == 5179
    assert idx_manifest["ids_match"] is True


def test_populated_production_bail_cancellation_and_anticipatory_retrieval() -> None:
    """Real bail cancellation and anticipatory queries retrieve verified passages with traceable refs."""
    cancel_res = retrieve_case_passages("list of bail cancellation case", chroma_dir=CHROMA_DIR, top_k=5)
    assert cancel_res["status"] == "ok"
    assert cancel_res["topic"] == "Bail cancellation"
    assert cancel_res["selected_case_id"] is not None
    assert 1 <= len(cancel_res["passages"]) <= 5
    for p in cancel_res["passages"]:
        assert p["case_id"] == cancel_res["selected_case_id"]
        assert p["page_or_para"].startswith("Page ")
        assert p["chunk_id"].startswith(f"{cancel_res['selected_case_id']}_c")

    ant_res = retrieve_case_passages("Quiz me on anticipatory bail", chroma_dir=CHROMA_DIR, top_k=5)
    assert ant_res["status"] == "ok"
    assert ant_res["topic"] == "Anticipatory bail"
    assert len(ant_res["passages"]) >= 1
    assert all(p["case_id"] == ant_res["selected_case_id"] for p in ant_res["passages"])


def test_verification_gates_reject_missing_corrupt_mismatched_and_ambiguous_pdfs(tmp_path: Path, monkeypatch) -> None:
    """Missing, corrupted/unreadable, metadata-mismatched, and ambiguous PDFs are never marked verified."""
    rows = []
    for idx, cid in enumerate(["0001", "0002", "0003", "0004"], start=1):
        row = {col: "" for col in REQUIRED_COLUMNS}
        row.update(
            {
                "case_id": cid,
                "case_title": f"State v. Sample {idx}",
                "court": "Delhi High Court",
                "date": "2024-05-10",
                "judge": "J. Sample",
                "ipc_sections": "['420']",
                "bail_type": "Regular",
                "bail_cancellation_case": "True",
                "landmark_case": "False",
                "accused_name": f"SamplePerson{idx}",
                "prior_cases": "Unknown",
                "bail_outcome": "Rejected",
                "bail_outcome_label_detailed": "Bail granted; cancellation dismissed",
                "crime_type": "Fraud",
                "facts": "Facts.",
                "legal_issues": "Issue.",
                "judgment_reason": "Reason.",
                "summary": "Summary.",
                "parity_argument_used": "False",
                "legal_principles_discussed": "[]",
                "region": "Delhi",
                "source_filename": f"TEST000{idx}.PDF",
            }
        )
        rows.append(row)

    wb = tmp_path / "wb.xlsx"
    pd.DataFrame(rows).to_excel(wb, index=False)

    raw_dir = tmp_path / "raw_pdfs"
    raw_dir.mkdir()
    # 0001: missing PDF
    # 0002: corrupted bytes (extraction_error)
    (raw_dir / "TEST0002.PDF").write_bytes(b"not a valid pdf")

    import src.acquisition as acq_mod

    monkeypatch.setattr(
        acq_mod,
        "locate_and_extract_pdfs",
        lambda **_kwargs: {
            "total_requested": 4,
            "located_count": 3,
            "missing_count": 1,
            "missing_filenames": ["TEST0001.PDF"],
        },
    )

    # Mock extract_judgment_blocks for 0003 (metadata mismatch) and 0004 (ambiguous cancellation)
    def fake_extract(pdf_path: Path):
        if pdf_path.name == "TEST0002.PDF":
            raise ValueError("Corrupt PDF")
        if pdf_path.name == "TEST0003.PDF":
            return [("Page 1", "word " * 200)], {"page_count": 1, "word_count": 200, "printable_ratio": 1.0}
        return [
            ("Page 1, Para 1", ("The High Court of Delhi in 2024 heard this bail matter. " * 25).strip()),
        ], {"page_count": 1, "word_count": 300, "printable_ratio": 1.0}

    (raw_dir / "TEST0003.PDF").write_bytes(b"%PDF-1.4")
    (raw_dir / "TEST0004.PDF").write_bytes(b"%PDF-1.4")
    monkeypatch.setattr(acq_mod, "extract_judgment_blocks", fake_extract)

    res = acquire_and_verify_judgments(
        workbook_path=wb,
        raw_pdfs_dir=raw_dir,
        verified_dir=tmp_path / "verified",
        acquisition_manifest_path=tmp_path / "acq.json",
        verification_manifest_path=tmp_path / "ver.json",
    )
    assert res["verified_ready_count"] == 0
    assert res["rejected_counts"]["missing_pdf"] == 1
    assert res["rejected_counts"]["extraction_error"] == 1
    assert res["rejected_counts"]["metadata_mismatch"] == 1
    assert res["rejected_counts"]["ambiguous_cancellation_outcome"] == 1


def test_authenticity_and_cancellation_helpers() -> None:
    """Verify metadata authenticity and unambiguous cancellation polarity checks."""
    assert _verify_metadata_authenticity("Delhi High Court 2024 bail application", "Delhi High Court", "2024-05-10") is True
    assert _verify_metadata_authenticity("Unrelated text without bail or court", "Delhi High Court", "2024-05-10") is False
    assert _verify_cancellation_outcome_from_text("The application to cancel bail is dismissed.") == "refused"
    assert _verify_cancellation_outcome_from_text("The application to cancel bail is allowed.") == "granted"
    assert _verify_cancellation_outcome_from_text("The matter was adjourned.") is None
