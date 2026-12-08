"""Phase 1.1: Conservative loading, cleaning, redaction, and audit of BailQuiz_Project_Dataset.xlsx."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.config import DATA_DIR, WORKBOOK_PATH

PROCESSED_DIR = DATA_DIR / "processed"
CANDIDATE_RECORDS_PATH = PROCESSED_DIR / "candidate_cases.jsonl"
MANIFEST_PATH = PROCESSED_DIR / "ingestion_manifest.json"

REQUIRED_COLUMNS: tuple[str, ...] = (
    "case_id",
    "case_title",
    "court",
    "date",
    "judge",
    "ipc_sections",
    "bail_type",
    "bail_cancellation_case",
    "landmark_case",
    "accused_name",
    "prior_cases",
    "bail_outcome",
    "bail_outcome_label_detailed",
    "crime_type",
    "facts",
    "legal_issues",
    "judgment_reason",
    "summary",
    "parity_argument_used",
    "legal_principles_discussed",
    "region",
    "source_filename",
    "special_laws",
)

DOWNSTREAM_TEXT_FIELDS: tuple[str, ...] = (
    "case_title",
    "facts",
    "legal_issues",
    "judgment_reason",
    "summary",
    "bail_outcome_label_detailed",
)

_STOPWORD_NAME_TOKENS = {
    "alias",
    "aka",
    "and",
    "another",
    "applicant",
    "accused",
    "state",
    "others",
    "unknown",
    "the",
    "ors",
    "anr",
    "son",
    "daughter",
    "wife",
    "shri",
    "smt",
    "mr",
    "mrs",
    "ms",
    "dr",
}


@dataclass(frozen=True)
class SheetSummary:
    """Before-and-after row and column counts for one workbook sheet."""

    sheet_name: str
    columns: list[str]
    input_rows: int
    output_rows: int


def _clean_whitespace(value: Any) -> str | None:
    """Trim and collapse internal whitespace; return None for blank/null values."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    text = str(value).strip()
    if not text or text.lower() in {"nan", "none", "null"}:
        return None
    return re.sub(r"\s+", " ", text)


def _standardise_case_id(value: Any) -> str | None:
    """Preserve leading zeros in string case IDs while cleaning whitespace."""
    cleaned = _clean_whitespace(value)
    if cleaned is None:
        return None
    if re.fullmatch(r"\d+", cleaned) and len(cleaned) < 4:
        return cleaned.zfill(4)
    return cleaned


def _standardise_date(value: Any) -> str | None:
    """Standardise valid dates to ISO YYYY-MM-DD without inventing missing dates."""
    cleaned = _clean_whitespace(value)
    if cleaned is None:
        return None
    parsed = pd.to_datetime(cleaned, errors="coerce")
    if pd.isna(parsed):
        return cleaned
    return parsed.strftime("%Y-%m-%d")


def _standardise_optional_bool(value: Any) -> bool | str | None:
    """Parse clear booleans while keeping Unknown/missing distinct from False."""
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text or text in {"nan", "none", "null"}:
        return None
    if text in {"true", "yes", "1"}:
        return True
    if text in {"false", "no", "0"}:
        return False
    if text == "unknown":
        return "Unknown"
    return str(value).strip()


def _extract_name_patterns(accused_name: str | None) -> list[str]:
    """Build redaction patterns from accused_name and any listed aliases."""
    if not accused_name:
        return []

    patterns: list[str] = []
    # Split multiple accused or alias clauses (e.g. "A @ B", "A alias B", "A, B")
    clauses = re.split(r"[,;/()]+|\balias\b|@", accused_name, flags=re.IGNORECASE)
    for clause in clauses:
        phrase = re.sub(r"\s+", " ", clause).strip()
        if len(phrase) >= 3 and phrase.lower() not in _STOPWORD_NAME_TOKENS:
            patterns.append(phrase)
        for token in re.split(r"\s+", phrase):
            clean_tok = token.strip(".,:;()[]{}\"'")
            if len(clean_tok) >= 3 and clean_tok.lower() not in _STOPWORD_NAME_TOKENS:
                patterns.append(clean_tok)

    # Deduplicate longest-first so full names match before single tokens
    unique = sorted(set(patterns), key=len, reverse=True)
    return unique


def redact_names(text: str | None, accused_name: str | None) -> tuple[str | None, bool]:
    """Replace accused names and aliases with neutral role 'the applicant'."""
    if text is None:
        return None, True

    patterns = _extract_name_patterns(accused_name)
    redacted = text
    for pat in patterns:
        regex = re.compile(r"(?<!\w)" + re.escape(pat) + r"(?!\w)", flags=re.IGNORECASE)
        redacted = regex.sub("the applicant", redacted)

    # Collapse repeated neutral replacements (e.g. "the applicant the applicant")
    redacted = re.sub(
        r"(?:\bthe applicant\b(?:\s+the applicant\b)+)",
        "the applicant",
        redacted,
        flags=re.IGNORECASE,
    )

    # Verify none of the extracted patterns remain
    still_present = any(
        re.search(r"(?<!\w)" + re.escape(pat) + r"(?!\w)", redacted, flags=re.IGNORECASE)
        for pat in patterns
    )
    return redacted, not still_present


def _detect_conflicting_cancellation_outcome(
    is_cancellation: bool | str | None,
    bail_outcome: str | None,
    detailed_label: str | None,
) -> bool:
    """Flag cancellation rows where binary bail_outcome conflicts with detailed wording."""
    if is_cancellation is not True or not bail_outcome or not detailed_label:
        return False
    lower_detail = detailed_label.lower()
    if bail_outcome == "Rejected" and any(k in lower_detail for k in ("grant", "allow")):
        return True
    if bail_outcome == "Granted" and any(k in lower_detail for k in ("dismiss", "refus", "reject")):
        return True
    return False


def load_workbook_sheets(workbook_path: Path) -> dict[str, pd.DataFrame]:
    """Load every sheet from the Excel workbook preserving string IDs."""
    if not workbook_path.is_file():
        raise FileNotFoundError(f"Workbook not found: {workbook_path}")

    excel_file = pd.ExcelFile(workbook_path, engine="openpyxl")
    sheets: dict[str, pd.DataFrame] = {}
    for sheet_name in excel_file.sheet_names:
        df = pd.read_excel(
            excel_file,
            sheet_name=sheet_name,
            dtype=str,
            keep_default_na=False,
        )
        sheets[sheet_name] = df
    return sheets


def clean_candidate_dataset(
    workbook_path: Path = WORKBOOK_PATH,
    output_dir: Path = PROCESSED_DIR,
    verified_judgments_dir: Path | None = None,
    verification_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Load, clean, redact, and audit all rows without modifying the source workbook."""
    verification_manifest: dict[str, dict[str, Any]] = {}
    if verification_manifest_path is not None and verification_manifest_path.is_file():
        verification_manifest = json.loads(
            verification_manifest_path.read_text(encoding="utf-8")
        )
    sheets = load_workbook_sheets(workbook_path)
    if not sheets:
        raise ValueError(f"Workbook contains no sheets: {workbook_path}")

    # Identify primary case sheet (Sheet1 or first sheet containing case_id)
    case_sheet_name = next(
        (name for name, df in sheets.items() if "case_id" in df.columns),
        None,
    )
    if case_sheet_name is None:
        raise ValueError("Missing required 'case_id' column in all workbook sheets.")

    case_df = sheets[case_sheet_name]
    missing_cols = [col for col in REQUIRED_COLUMNS if col not in case_df.columns]
    if missing_cols:
        raise ValueError(f"Missing required columns in {case_sheet_name}: {missing_cols}")

    seen_case_ids: set[str] = set()
    cleaned_records: list[dict[str, Any]] = []

    # Pre-compute text duplicate signatures across rows
    text_sig_counts: dict[tuple[str | None, ...], int] = {}
    for _, row in case_df.iterrows():
        sig = tuple(_clean_whitespace(row[c]) for c in ("facts", "legal_issues", "judgment_reason", "summary"))
        text_sig_counts[sig] = text_sig_counts.get(sig, 0) + 1

    for row_index, row in case_df.iterrows():
        raw_case_id = _standardise_case_id(row["case_id"])
        raw_accused_name = _clean_whitespace(row["accused_name"])
        bail_type = _clean_whitespace(row["bail_type"]) or "Unknown"
        bail_cancellation_case = _standardise_optional_bool(row["bail_cancellation_case"])
        landmark_case = _standardise_optional_bool(row["landmark_case"])
        parity_argument_used = _standardise_optional_bool(row["parity_argument_used"])
        prior_cases = _standardise_optional_bool(row["prior_cases"])
        bail_outcome = _clean_whitespace(row["bail_outcome"])
        source_filename = _clean_whitespace(row["source_filename"])

        review_flags: list[str] = []

        if raw_case_id is None:
            review_flags.append("missing_case_id")
        elif raw_case_id in seen_case_ids:
            review_flags.append("duplicate_case_id")
        else:
            seen_case_ids.add(raw_case_id)

        sig = tuple(_clean_whitespace(row[c]) for c in ("facts", "legal_issues", "judgment_reason", "summary"))
        if text_sig_counts.get(sig, 0) > 1:
            review_flags.append("duplicate_text_row")

        raw_detailed_label = _clean_whitespace(row["bail_outcome_label_detailed"])
        if _detect_conflicting_cancellation_outcome(
            bail_cancellation_case,
            bail_outcome,
            raw_detailed_label,
        ):
            review_flags.append("conflicting_cancellation_outcome")

        # Check for verified primary judgment availability (summary/filename alone is insufficient)
        has_verified_judgment = False
        if verified_judgments_dir is not None and source_filename:
            candidate_txt = verified_judgments_dir / f"{Path(source_filename).stem}.txt"
            has_verified_judgment = candidate_txt.is_file()
        if not has_verified_judgment:
            review_flags.append("missing_verified_judgment")

        # Redact accused names and aliases from downstream text fields
        redacted_fields: dict[str, str | None] = {}
        redaction_ok = True
        for field in DOWNSTREAM_TEXT_FIELDS:
            cleaned_val = _clean_whitespace(row[field])
            redacted_val, ok = redact_names(cleaned_val, raw_accused_name)
            redacted_fields[field] = redacted_val
            if not ok:
                redaction_ok = False

        if not redaction_ok:
            review_flags.append("redaction_incomplete")

        # Withhold uncertain text if redaction failed
        if not redaction_ok:
            for field in DOWNSTREAM_TEXT_FIELDS:
                redacted_fields[field] = None

        vm_entry = verification_manifest.get(raw_case_id or "")
        outcome_verified_from_judgment = bool(
            vm_entry
            and vm_entry.get("verified_ready") is True
            and vm_entry.get("cancellation_outcome") in {"granted", "refused"}
        )
        if outcome_verified_from_judgment and "conflicting_cancellation_outcome" in review_flags:
            review_flags.append("outcome_verified_from_judgment")

        if vm_entry is not None and vm_entry.get("verified_ready") is not True:
            verified_ready = False
            vm_reason = str(vm_entry.get("reason") or "needs_review")
        else:
            vm_reason = None
            verified_ready = (
                has_verified_judgment
                and redaction_ok
                and "missing_case_id" not in review_flags
                and "duplicate_case_id" not in review_flags
                and (
                    "conflicting_cancellation_outcome" not in review_flags
                    or outcome_verified_from_judgment
                )
            )

        if verified_ready:
            review_status = "verified_ready"
        elif "missing_case_id" in review_flags or "duplicate_case_id" in review_flags:
            review_status = "flagged_id_issue"
        elif vm_reason is not None:
            review_status = vm_reason
        elif "conflicting_cancellation_outcome" in review_flags:
            review_status = "needs_review_conflicting_outcome"
        else:
            review_status = "needs_review_missing_judgment"

        record_id = raw_case_id if raw_case_id is not None else f"ROW_{row_index + 1:04d}"

        record: dict[str, Any] = {
            "source_row_index": int(row_index) + 1,
            "case_id": raw_case_id,
            "neutral_label": f"Case {record_id}",
            "court": _clean_whitespace(row["court"]),
            "date": _standardise_date(row["date"]),
            "judge": _clean_whitespace(row["judge"]),
            "ipc_sections": _clean_whitespace(row["ipc_sections"]),
            "special_laws": _clean_whitespace(row["special_laws"]),
            "bail_type": bail_type,
            "bail_cancellation_case": bail_cancellation_case,
            "landmark_case": landmark_case,
            "prior_cases": prior_cases,
            "parity_argument_used": parity_argument_used,
            "bail_outcome": bail_outcome,
            "crime_type": _clean_whitespace(row["crime_type"]),
            "legal_principles_discussed": _clean_whitespace(row["legal_principles_discussed"]),
            "region": _clean_whitespace(row["region"]),
            "source_filename": source_filename,
            "case_title_redacted": redacted_fields["case_title"],
            "facts_redacted": redacted_fields["facts"],
            "legal_issues_redacted": redacted_fields["legal_issues"],
            "judgment_reason_redacted": redacted_fields["judgment_reason"],
            "summary_redacted": redacted_fields["summary"],
            "bail_outcome_label_detailed_redacted": redacted_fields["bail_outcome_label_detailed"],
            "verified_ready": verified_ready,
            "quiz_ready": verified_ready,
            "review_status": review_status,
            "review_flags": review_flags,
        }
        cleaned_records.append(record)

    output_dir.mkdir(parents=True, exist_ok=True)
    records_path = output_dir / CANDIDATE_RECORDS_PATH.name
    with records_path.open("w", encoding="utf-8", newline="\n") as f:
        for rec in cleaned_records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")

    sheet_summaries = [
        {
            "sheet_name": name,
            "columns": list(df.columns),
            "column_count": len(df.columns),
            "input_rows": len(df),
            "output_rows": len(cleaned_records) if name == case_sheet_name else len(df),
        }
        for name, df in sheets.items()
    ]

    flagged_count = sum(1 for r in cleaned_records if not r["verified_ready"])
    manifest = {
        "workbook_path": str(workbook_path),
        "case_sheet": case_sheet_name,
        "sheets": sheet_summaries,
        "total_input_rows": len(case_df),
        "total_output_records": len(cleaned_records),
        "verified_ready_count": len(cleaned_records) - flagged_count,
        "flagged_for_review_count": flagged_count,
        "records_path": str(records_path),
    }

    manifest_path = output_dir / MANIFEST_PATH.name
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    v_dir = PROCESSED_DIR / "verified_judgments"
    v_manifest = PROCESSED_DIR / "verification_manifest.json"
    summary = clean_candidate_dataset(
        verified_judgments_dir=v_dir if v_dir.is_dir() else None,
        verification_manifest_path=v_manifest if v_manifest.is_file() else None,
    )
    print(json.dumps(summary, indent=2))
