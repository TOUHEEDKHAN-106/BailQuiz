"""Phase 9: Verified judgment PDF acquisition, extraction, verification, and redaction."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import zipfile
from collections import Counter
from pathlib import Path
from typing import Any

import pandas as pd
from huggingface_hub import hf_hub_download
from pypdf import PdfReader

from src.config import DATA_DIR, WORKBOOK_PATH
from src.data_cleaner import (
    PROCESSED_DIR,
    _clean_whitespace,
    _detect_conflicting_cancellation_outcome,
    _standardise_case_id,
    _standardise_optional_bool,
    redact_names,
)
from src.guardrails import _PASSAGE_CANCEL_GRANTED_RE, _PASSAGE_CANCEL_REFUSED_RE

logger = logging.getLogger("bailquiz.acquisition")

HF_DATASET_REPO = "SnehaDeshmukh/IndianBailJudgments-1200"
HF_PDF_ZIP_NAME = "IndianBailJudgments-1200_PDFS.zip"

RAW_PDFS_DIR = DATA_DIR / "raw_pdfs"
VERIFIED_JUDGMENTS_DIR = PROCESSED_DIR / "verified_judgments"
ACQUISITION_MANIFEST_PATH = PROCESSED_DIR / "acquisition_manifest.json"
VERIFICATION_MANIFEST_PATH = PROCESSED_DIR / "verification_manifest.json"

MIN_JUDGMENT_WORDS = 150
MIN_PRINTABLE_RATIO = 0.90

_NUMBERED_PARA_RE = re.compile(r"^\s*(?:(\d{1,3})\.|(?:\((\d{1,3})\)))\s+([A-Z\"'(\[].*)$")
_BAIL_CONTEXT_RE = re.compile(r"\b(bail|anticipatory|438|439|custody|accused|applicant|petitioner)\b", re.IGNORECASE)


def locate_and_extract_pdfs(
    workbook_path: Path = WORKBOOK_PATH,
    raw_pdfs_dir: Path = RAW_PDFS_DIR,
    repo_id: str = HF_DATASET_REPO,
    zip_filename: str = HF_PDF_ZIP_NAME,
    local_files_only: bool = True,
) -> dict[str, Any]:
    """Locate original PDFs matching workbook source_filename values from Hugging Face archive."""
    df = pd.read_excel(workbook_path, dtype=str, keep_default_na=False)
    needed = {
        _clean_whitespace(sf).lower(): _clean_whitespace(sf)
        for sf in df["source_filename"]
        if _clean_whitespace(sf)
    }

    raw_pdfs_dir.mkdir(parents=True, exist_ok=True)
    missing_locally = [orig for orig in needed.values() if not (raw_pdfs_dir / orig).is_file()]

    if missing_locally:
        try:
            zip_path = hf_hub_download(
                repo_id=repo_id,
                filename=zip_filename,
                repo_type="dataset",
                local_files_only=local_files_only,
            )
        except Exception as exc:
            logger.error("Failed to download/locate PDF archive: %s", type(exc).__name__)
            raise RuntimeError(f"Could not access {zip_filename}: {exc}") from exc

        with zipfile.ZipFile(zip_path) as zf:
            entries = {
                name.split("/")[-1].lower(): name
                for name in zf.namelist()
                if name.lower().endswith(".pdf")
            }
            for low_name, orig_name in needed.items():
                target = raw_pdfs_dir / orig_name
                if not target.is_file() and low_name in entries:
                    target.write_bytes(zf.read(entries[low_name]))

    located = sorted(orig for orig in needed.values() if (raw_pdfs_dir / orig).is_file())
    missing = sorted(orig for orig in needed.values() if not (raw_pdfs_dir / orig).is_file())
    return {
        "total_requested": len(needed),
        "located_count": len(located),
        "missing_count": len(missing),
        "missing_filenames": missing,
    }


def extract_judgment_blocks(pdf_path: Path) -> tuple[list[tuple[str, str]], dict[str, Any]]:
    """Extract text blocks from a judgment PDF preserving honest page and printed para refs."""
    reader = PdfReader(str(pdf_path))
    blocks: list[tuple[str, str]] = []
    all_text_parts: list[str] = []

    for page_num, page in enumerate(reader.pages, start=1):
        page_text = (page.extract_text() or "").replace("\r\n", "\n").replace("\r", "\n")
        if not page_text.strip():
            continue
        all_text_parts.append(page_text)

        # Split page into paragraph blocks by blank lines or printed numbered paragraphs
        raw_lines = page_text.split("\n")
        current_ref = f"Page {page_num}"
        current_lines: list[str] = []

        def _flush_block() -> None:
            joined = re.sub(r"\s+", " ", " ".join(current_lines)).strip()
            if joined:
                blocks.append((current_ref, joined))
            current_lines.clear()

        for line in raw_lines:
            stripped = line.strip()
            if not stripped:
                _flush_block()
                current_ref = f"Page {page_num}"
                continue

            para_match = _NUMBERED_PARA_RE.match(stripped)
            if para_match:
                _flush_block()
                para_no = para_match.group(1) or para_match.group(2)
                current_ref = f"Page {page_num}, Para {para_no}"
                current_lines.append(stripped)
            else:
                current_lines.append(stripped)

        _flush_block()

    joined_all = "\n".join(all_text_parts)
    words = re.findall(r"[A-Za-z0-9]+", joined_all)
    printable_ratio = (
        sum(1 for ch in joined_all if ch.isprintable() or ch in "\n\r\t") / len(joined_all)
        if joined_all
        else 0.0
    )
    meta = {
        "page_count": len(reader.pages),
        "word_count": len(words),
        "printable_ratio": round(printable_ratio, 4),
    }
    return blocks, meta


def _verify_metadata_authenticity(full_text: str, court: str | None, date_str: str | None) -> bool:
    """Check that extracted text matches expected court/year/bail domain markers."""
    if not _BAIL_CONTEXT_RE.search(full_text):
        return False

    year = (date_str or "")[:4]
    has_year = bool(year and year.isdigit() and year in full_text)

    court_words = [
        w for w in re.findall(r"[A-Za-z]{4,}", court or "")
        if w.lower() not in {"high", "court", "india", "judicature", "bench"}
    ]
    lower_text = full_text.lower()
    has_court = any(w.lower() in lower_text for w in court_words) if court_words else False
    return has_year or has_court


def _verify_cancellation_outcome_from_text(full_text: str) -> str | None:
    """Determine cancellation polarity from primary judgment text when unambiguous."""
    refused = bool(_PASSAGE_CANCEL_REFUSED_RE.search(full_text))
    granted = bool(_PASSAGE_CANCEL_GRANTED_RE.search(full_text))
    if refused and not granted:
        return "refused"
    if granted and not refused:
        return "granted"
    return None


def acquire_and_verify_judgments(
    workbook_path: Path = WORKBOOK_PATH,
    raw_pdfs_dir: Path = RAW_PDFS_DIR,
    verified_dir: Path = VERIFIED_JUDGMENTS_DIR,
    acquisition_manifest_path: Path = ACQUISITION_MANIFEST_PATH,
    verification_manifest_path: Path = VERIFICATION_MANIFEST_PATH,
    local_files_only: bool = True,
) -> dict[str, Any]:
    """Run full Phase 9 acquisition, PDF extraction, verification, and redaction."""
    pdf_loc = locate_and_extract_pdfs(
        workbook_path=workbook_path,
        raw_pdfs_dir=raw_pdfs_dir,
        local_files_only=local_files_only,
    )

    df = pd.read_excel(workbook_path, dtype=str, keep_default_na=False)
    verified_dir.mkdir(parents=True, exist_ok=True)
    # Remove stale files so verification manifest stays strictly in sync
    for old_txt in verified_dir.glob("*.txt"):
        old_txt.unlink()

    counts: Counter[str] = Counter()
    seen_hashes: dict[str, str] = {}
    per_case_manifest: dict[str, dict[str, Any]] = {}

    for _, row in df.iterrows():
        case_id = _standardise_case_id(row["case_id"]) or ""
        source_filename = _clean_whitespace(row["source_filename"]) or ""
        accused_name = _clean_whitespace(row["accused_name"])
        bail_type = _clean_whitespace(row["bail_type"]) or "Unknown"
        is_cancellation = _standardise_optional_bool(row["bail_cancellation_case"])
        bail_outcome = _clean_whitespace(row["bail_outcome"])
        detailed_label = _clean_whitespace(row["bail_outcome_label_detailed"])
        court = _clean_whitespace(row["court"])
        date_str = _clean_whitespace(row["date"])

        if not case_id or not source_filename:
            counts["invalid_row_metadata"] += 1
            continue

        pdf_path = raw_pdfs_dir / source_filename
        if not pdf_path.is_file():
            counts["missing_pdf"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "missing_pdf",
            }
            continue

        try:
            blocks, pdf_meta = extract_judgment_blocks(pdf_path)
        except Exception as exc:
            logger.warning("PDF extraction error case_id=%s err=%s", case_id, type(exc).__name__)
            counts["extraction_error"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "extraction_error",
            }
            continue

        counts["extracted_ok"] += 1
        full_text = "\n".join(body for _, body in blocks)

        if (
            not blocks
            or pdf_meta["word_count"] < MIN_JUDGMENT_WORDS
            or pdf_meta["printable_ratio"] < MIN_PRINTABLE_RATIO
        ):
            counts["incomplete_or_unreadable"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "incomplete_or_unreadable",
                **pdf_meta,
            }
            continue

        norm_hash = hashlib.sha256(
            re.sub(r"\s+", " ", full_text.lower()).strip().encode("utf-8")
        ).hexdigest()
        if norm_hash in seen_hashes:
            counts["duplicate_judgment"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "duplicate_judgment",
                "duplicate_of_case_id": seen_hashes[norm_hash],
                **pdf_meta,
            }
            continue
        seen_hashes[norm_hash] = case_id

        if not _verify_metadata_authenticity(full_text, court, date_str):
            counts["metadata_mismatch"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "metadata_mismatch",
                **pdf_meta,
            }
            continue

        # Topic scope gate (first-release topics only)
        if is_cancellation is True:
            topic = "Bail cancellation"
        elif bail_type == "Anticipatory":
            topic = "Anticipatory bail"
        else:
            counts["unsupported_topic_first_release"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "unsupported_topic_first_release",
                **pdf_meta,
            }
            continue

        # Outcome verification for cancellation cases (especially conflicting workbook rows)
        cancellation_outcome: str | None = None
        has_conflict = _detect_conflicting_cancellation_outcome(
            is_cancellation, bail_outcome, detailed_label
        )
        if topic == "Bail cancellation":
            cancellation_outcome = _verify_cancellation_outcome_from_text(full_text)
            if has_conflict and cancellation_outcome is None:
                counts["ambiguous_cancellation_outcome"] += 1
                per_case_manifest[case_id] = {
                    "case_id": case_id,
                    "source_filename": source_filename,
                    "verified_ready": False,
                    "reason": "ambiguous_cancellation_outcome",
                    **pdf_meta,
                }
                continue

        # Redact accused names and aliases across every extracted block
        redacted_blocks: list[str] = []
        redaction_failed = False
        for ref, body in blocks:
            redacted_body, ok = redact_names(body, accused_name)
            if not ok or not redacted_body:
                redaction_failed = True
                break
            redacted_blocks.append(f"[{ref}] {redacted_body}")

        if redaction_failed:
            counts["redaction_failed"] += 1
            per_case_manifest[case_id] = {
                "case_id": case_id,
                "source_filename": source_filename,
                "verified_ready": False,
                "reason": "redaction_failed",
                **pdf_meta,
            }
            continue

        # Passed all verification and redaction checks -> write verified text
        out_txt = verified_dir / f"{Path(source_filename).stem}.txt"
        out_txt.write_text("\n\n".join(redacted_blocks) + "\n", encoding="utf-8")

        counts["verified_ready"] += 1
        counts[f"verified_topic_{topic}"] += 1
        per_case_manifest[case_id] = {
            "case_id": case_id,
            "source_filename": source_filename,
            "topic": topic,
            "cancellation_outcome": cancellation_outcome,
            "had_workbook_conflict": has_conflict,
            "verified_ready": True,
            "reason": "verified",
            "sha256": norm_hash,
            **pdf_meta,
        }

    summary = {
        "source_repo": HF_DATASET_REPO,
        "workbook_path": str(workbook_path),
        "raw_pdfs_dir": str(raw_pdfs_dir),
        "verified_dir": str(verified_dir),
        "total_candidates": len(df),
        "located_pdfs": pdf_loc["located_count"],
        "missing_pdfs": pdf_loc["missing_count"],
        "extracted_ok": counts["extracted_ok"],
        "extraction_errors": counts["extraction_error"],
        "verified_ready_count": counts["verified_ready"],
        "verified_anticipatory_count": counts["verified_topic_Anticipatory bail"],
        "verified_cancellation_count": counts["verified_topic_Bail cancellation"],
        "rejected_counts": {
            k: v
            for k, v in counts.items()
            if k not in {"extracted_ok", "verified_ready"}
            and not k.startswith("verified_topic_")
        },
    }

    acquisition_manifest_path.parent.mkdir(parents=True, exist_ok=True)
    acquisition_manifest_path.write_text(
        json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    verification_manifest_path.write_text(
        json.dumps(per_case_manifest, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    return summary


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    res = acquire_and_verify_judgments(local_files_only=True)
    print(json.dumps(res, indent=2))
