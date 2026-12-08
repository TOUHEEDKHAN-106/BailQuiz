"""Phase 2: Paragraph-aligned chunking with sentence-boundary fallback for verified judgments."""

from __future__ import annotations

import json
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from src.data_cleaner import CANDIDATE_RECORDS_PATH, PROCESSED_DIR

CHUNKS_OUTPUT_PATH = PROCESSED_DIR / "judgment_chunks.jsonl"
CHUNKING_MANIFEST_PATH = PROCESSED_DIR / "chunking_manifest.json"
DEFAULT_VERIFIED_JUDGMENTS_DIR = PROCESSED_DIR / "verified_judgments"

# Chunking parameters (documented in docs/implementation.md Phase 2)
MAX_CHUNK_CHARS = 1200  # Unit: characters
SENTENCE_OVERLAP = 1    # Unit: sentences (applied only to oversized-paragraph splits)

_REF_MARKER_RE = re.compile(r"^\[(?P<ref>(?:Page|Para|Paragraph)[^\]]+)\]\s*(?P<body>.*)$", re.IGNORECASE)
_PARA_NUM_RE = re.compile(r"^Para(?:graph)?\s*(\d+)$", re.IGNORECASE)


@dataclass(frozen=True)
class VerifiedParagraph:
    """One verified, redacted paragraph with its mandatory source reference."""

    page_or_para: str
    text: str


def _format_ref_range(refs: list[str]) -> str:
    """Format a single reference or a start-to-end range when spanning multiple items."""
    if len(refs) == 1 or refs[0] == refs[-1]:
        return refs[0]

    first_match = _PARA_NUM_RE.fullmatch(refs[0].strip())
    last_match = _PARA_NUM_RE.fullmatch(refs[-1].strip())
    if first_match and last_match:
        return f"Para {first_match.group(1)}-{last_match.group(1)}"
    return f"{refs[0]} - {refs[-1]}"


def _split_sentences(text: str) -> list[str]:
    """Split text into sentences while avoiding common legal abbreviation breaks."""
    protected = re.sub(
        r"\b(Sec|Art|No|v|vs|Ors|Anr|Para|S\.C|H\.C|Cr\.P\.C|I\.P\.C|B\.N\.S\.S)\.",
        r"\1<DOT>",
        text,
        flags=re.IGNORECASE,
    )
    raw_parts = re.split(r"(?<=[.!?])\s+", protected.strip())
    sentences = [p.replace("<DOT>", ".").strip() for p in raw_parts if p.strip()]
    return sentences if sentences else [text.strip()]


def _split_oversized_paragraph(
    paragraph: VerifiedParagraph,
    max_chunk_chars: int,
    sentence_overlap: int,
) -> list[VerifiedParagraph]:
    """Split a single oversized paragraph at sentence boundaries with sentence overlap."""
    sentences = _split_sentences(paragraph.text)
    if len(sentences) <= 1:
        return [paragraph]

    pieces: list[VerifiedParagraph] = []
    start = 0
    while start < len(sentences):
        end = start
        current_parts: list[str] = []
        while end < len(sentences):
            candidate = " ".join(current_parts + [sentences[end]])
            if current_parts and len(candidate) > max_chunk_chars:
                break
            current_parts.append(sentences[end])
            end += 1

        pieces.append(
            VerifiedParagraph(
                page_or_para=paragraph.page_or_para,
                text=" ".join(current_parts),
            )
        )
        if end >= len(sentences):
            break
        step_back = min(sentence_overlap, max(0, len(current_parts) - 1))
        start = max(start + 1, end - step_back)

    return pieces


def parse_verified_judgment_text(raw_text: str) -> list[VerifiedParagraph]:
    """Parse redacted judgment text into VerifiedParagraph items with explicit references.

    Each non-empty block must begin with a bracketed reference such as
    ``[Para 1]`` or ``[Page 2, Para 4]``. Empty blocks are skipped (BQ-EC-008);
    non-empty blocks missing a source reference raise ValueError (BQ-EC-010).
    """
    blocks = [b.strip() for b in re.split(r"\n\s*\n", raw_text) if b.strip()]
    paragraphs: list[VerifiedParagraph] = []
    for block in blocks:
        single_line_body = re.sub(r"\s+", " ", block).strip()
        match = _REF_MARKER_RE.match(single_line_body)
        if not match:
            raise ValueError("Paragraph missing traceable page_or_para reference.")
        ref = match.group("ref").strip()
        body = match.group("body").strip()
        if not body:
            continue
        paragraphs.append(VerifiedParagraph(page_or_para=ref, text=body))
    return paragraphs


def chunk_judgment_paragraphs(
    case_id: str,
    paragraphs: list[VerifiedParagraph],
    topic: str | None = None,
    max_chunk_chars: int = MAX_CHUNK_CHARS,
    sentence_overlap: int = SENTENCE_OVERLAP,
) -> list[dict[str, Any]]:
    """Group consecutive paragraphs into ordered chunks with sentence-boundary fallback."""
    cleaned_paragraphs: list[VerifiedParagraph] = []
    for p in paragraphs:
        text = re.sub(r"\s+", " ", p.text).strip()
        ref = p.page_or_para.strip()
        if not text:
            continue
        if not ref:
            raise ValueError(f"Case {case_id}: chunk missing page_or_para reference.")
        cleaned_paragraphs.append(VerifiedParagraph(page_or_para=ref, text=text))

    grouped: list[tuple[list[str], str]] = []
    buf_texts: list[str] = []
    buf_refs: list[str] = []

    def _flush() -> None:
        if buf_texts:
            grouped.append((list(buf_refs), "\n\n".join(buf_texts)))
            buf_texts.clear()
            buf_refs.clear()

    for para in cleaned_paragraphs:
        if len(para.text) > max_chunk_chars:
            _flush()
            for piece in _split_oversized_paragraph(para, max_chunk_chars, sentence_overlap):
                grouped.append(([piece.page_or_para], piece.text))
            continue

        candidate = "\n\n".join(buf_texts + [para.text])
        if buf_texts and len(candidate) > max_chunk_chars:
            _flush()
        buf_texts.append(para.text)
        buf_refs.append(para.page_or_para)

    _flush()

    chunks: list[dict[str, Any]] = []
    for idx, (refs, chunk_text) in enumerate(grouped):
        chunk_rec: dict[str, Any] = {
            "chunk_id": f"{case_id}_c{idx:04d}",
            "case_id": case_id,
            "chunk_index": idx,
            "page_or_para": _format_ref_range(refs),
            "text": chunk_text,
        }
        if topic:
            chunk_rec["topic"] = topic
        chunks.append(chunk_rec)
    return chunks


def _resolve_topic(record: dict[str, Any]) -> str | None:
    """Map verified record flags to one of the two supported first-release topics."""
    if record.get("bail_cancellation_case") is True:
        return "Bail cancellation"
    if str(record.get("bail_type", "")).strip() == "Anticipatory":
        return "Anticipatory bail"
    return None


def build_judgment_chunks(
    candidate_records_path: Path = CANDIDATE_RECORDS_PATH,
    verified_judgments_dir: Path = DEFAULT_VERIFIED_JUDGMENTS_DIR,
    output_path: Path = CHUNKS_OUTPUT_PATH,
    manifest_path: Path = CHUNKING_MANIFEST_PATH,
    max_chunk_chars: int = MAX_CHUNK_CHARS,
    sentence_overlap: int = SENTENCE_OVERLAP,
) -> dict[str, Any]:
    """Chunk only eligible verified, redacted full-text judgments and replace prior output."""
    if not candidate_records_path.is_file():
        raise FileNotFoundError(f"Candidate records not found: {candidate_records_path}")

    records = [
        json.loads(line)
        for line in candidate_records_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]

    eligible_case_ids: list[str] = []
    skip_reasons: Counter[str] = Counter()
    all_chunks: list[dict[str, Any]] = []

    for rec in records:
        case_id = rec.get("case_id")
        if rec.get("verified_ready") is not True:
            reason = str(rec.get("review_status") or "not_verified_ready")
            skip_reasons[reason] += 1
            continue

        topic = _resolve_topic(rec)
        if topic is None:
            skip_reasons["unsupported_topic"] += 1
            continue

        source_filename = rec.get("source_filename") or ""
        judgment_path = verified_judgments_dir / f"{Path(source_filename).stem}.txt"
        if not judgment_path.is_file():
            skip_reasons["missing_verified_judgment_file"] += 1
            continue

        raw_text = judgment_path.read_text(encoding="utf-8")
        try:
            paragraphs = parse_verified_judgment_text(raw_text)
        except ValueError:
            skip_reasons["missing_page_or_para_reference"] += 1
            continue

        if not paragraphs:
            skip_reasons["empty_verified_judgment"] += 1
            continue

        eligible_case_ids.append(str(case_id))
        all_chunks.extend(
            chunk_judgment_paragraphs(
                case_id=str(case_id),
                paragraphs=paragraphs,
                topic=topic,
                max_chunk_chars=max_chunk_chars,
                sentence_overlap=sentence_overlap,
            )
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", encoding="utf-8", newline="\n") as f:
        for chunk in all_chunks:
            f.write(json.dumps(chunk, ensure_ascii=False) + "\n")

    manifest = {
        "candidate_records_path": str(candidate_records_path),
        "verified_judgments_dir": str(verified_judgments_dir),
        "output_path": str(output_path),
        "max_chunk_chars": max_chunk_chars,
        "sentence_overlap": sentence_overlap,
        "total_candidate_cases": len(records),
        "eligible_case_count": len(eligible_case_ids),
        "skipped_case_count": len(records) - len(eligible_case_ids),
        "skip_reasons": dict(skip_reasons),
        "total_chunks": len(all_chunks),
    }
    manifest_path.write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    result = build_judgment_chunks()
    print(json.dumps(result, indent=2))
