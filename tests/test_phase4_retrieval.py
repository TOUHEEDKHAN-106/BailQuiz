"""Phase 4 verification tests: single-case two-stage retrieval, RRF ranking, and scope checks."""

from __future__ import annotations

import json
from pathlib import Path

from src.indexer import CHROMA_DIR, index_chunks
from src.retriever import classify_request, retrieve_case_passages


def _build_fixture_db(tmp_path: Path, chunks: list[dict]) -> Path:
    chunks_path = tmp_path / "fixture_chunks.jsonl"
    chroma_dir = tmp_path / "fixture_chroma"
    chunks_path.write_text(
        "\n".join(json.dumps(c) for c in chunks) + "\n",
        encoding="utf-8",
    )
    index_chunks(chunks_path=chunks_path, chroma_dir=chroma_dir, batch_size=8)
    return chroma_dir


def _sample_multi_case_chunks() -> list[dict]:
    return [
        # Case 9201: Anticipatory bail (6 chunks -> top 5 returned)
        {
            "chunk_id": "9201_c0000",
            "case_id": "9201",
            "chunk_index": 0,
            "page_or_para": "Para 1",
            "topic": "Anticipatory bail",
            "text": "The applicant filed an application under Section 438 Cr.P.C. seeking anticipatory bail in a commercial dispute.",
        },
        {
            "chunk_id": "9201_c0001",
            "case_id": "9201",
            "chunk_index": 1,
            "page_or_para": "Para 2",
            "topic": "Anticipatory bail",
            "text": "The prosecution alleged misappropriation of funds and opposed pre-arrest protection.",
        },
        {
            "chunk_id": "9201_c0002",
            "case_id": "9201",
            "chunk_index": 2,
            "page_or_para": "Para 4",
            "topic": "Anticipatory bail",
            "text": "The Court reasoned that the dispute arose out of a documented civil agreement and documentary records are already seized.",
        },
        {
            "chunk_id": "9201_c0003",
            "case_id": "9201",
            "chunk_index": 3,
            "page_or_para": "Para 5",
            "topic": "Anticipatory bail",
            "text": "The Court further reasoned that the applicant appeared for questioning and custodial interrogation is unnecessary.",
        },
        {
            "chunk_id": "9201_c0004",
            "case_id": "9201",
            "chunk_index": 4,
            "page_or_para": "Para 7",
            "topic": "Anticipatory bail",
            "text": "Accordingly, anticipatory bail was granted subject to cooperation with the investigating officer.",
        },
        {
            "chunk_id": "9201_c0005",
            "case_id": "9201",
            "chunk_index": 5,
            "page_or_para": "Para 8",
            "topic": "Anticipatory bail",
            "text": "The petition stands disposed of with standard conditions.",
        },
        # Case 9202: Bail cancellation REFUSED (4 chunks -> fewer than 5 returned)
        {
            "chunk_id": "9202_c0000",
            "case_id": "9202",
            "chunk_index": 0,
            "page_or_para": "Para 1",
            "topic": "Bail cancellation",
            "text": "The complainant applied under Section 439(2) Cr.P.C. to cancel the bail earlier granted to the applicant.",
        },
        {
            "chunk_id": "9202_c0001",
            "case_id": "9202",
            "chunk_index": 1,
            "page_or_para": "Para 3",
            "topic": "Bail cancellation",
            "text": "It was alleged that the applicant attempted to contact witnesses after release on bail.",
        },
        {
            "chunk_id": "9202_c0002",
            "case_id": "9202",
            "chunk_index": 2,
            "page_or_para": "Page 3, Para 6",
            "topic": "Bail cancellation",
            "text": "The Court found no cogent material or supervening circumstance showing misuse of liberty.",
        },
        {
            "chunk_id": "9202_c0003",
            "case_id": "9202",
            "chunk_index": 3,
            "page_or_para": "Page 4, Para 8",
            "topic": "Bail cancellation",
            "text": "Therefore, the Court refused the request to cancel bail and dismissed the cancellation application, leaving earlier bail intact.",
        },
        # Case 9203: Bail cancellation GRANTED (must not be picked for refused cancellation)
        {
            "chunk_id": "9203_c0000",
            "case_id": "9203",
            "chunk_index": 0,
            "page_or_para": "Para 2",
            "topic": "Bail cancellation",
            "text": "The State moved to cancel bail citing post-release threats to the victim.",
        },
        {
            "chunk_id": "9203_c0001",
            "case_id": "9203",
            "chunk_index": 1,
            "page_or_para": "Para 5",
            "topic": "Bail cancellation",
            "text": "Police verification confirmed intimidation of a material witness; therefore the Court allowed the cancellation application and cancelled bail.",
        },
        # Case 9204: Anticipatory bail REFUSED (must not be confused with refused cancellation)
        {
            "chunk_id": "9204_c0000",
            "case_id": "9204",
            "chunk_index": 0,
            "page_or_para": "Para 3",
            "topic": "Anticipatory bail",
            "text": "The Court refused the application to grant anticipatory bail due to prima facie recovery requirements.",
        },
    ]


def test_production_collection_empty_returns_no_match_and_out_of_scope(tmp_path: Path) -> None:
    """Empty Chroma collection returns no_match for Q1/Q2 and out_of_scope for Q3."""
    empty_chunks = tmp_path / "empty.jsonl"
    empty_chunks.write_text("", encoding="utf-8")
    empty_chroma = tmp_path / "empty_chroma"
    index_chunks(chunks_path=empty_chunks, chroma_dir=empty_chroma)

    r1 = retrieve_case_passages(
        "Find an anticipatory bail case and show the court’s reasoning.",
        chroma_dir=empty_chroma,
    )
    assert r1["status"] == "no_match"
    assert r1["passages"] == []

    r2 = retrieve_case_passages(
        "Find a case where the court refused to cancel bail.",
        chroma_dir=empty_chroma,
    )
    assert r2["status"] == "no_match"
    assert r2["passages"] == []

    r3 = retrieve_case_passages(
        "Find a judgment about property registration fees.",
        chroma_dir=empty_chroma,
    )
    assert r3["status"] == "out_of_scope"
    assert r3["passages"] == []


def test_q1_anticipatory_bail_single_case_rrf_sorted(tmp_path: Path) -> None:
    """Q1 selects one Anticipatory bail case, returns <= 5 distinct passages sorted by RRF."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    res = retrieve_case_passages(
        "Find an anticipatory bail case and show the court’s reasoning.",
        chroma_dir=chroma_dir,
        top_k=5,
    )
    assert res["status"] == "ok"
    assert res["selected_case_id"] in {"9201", "9204"}
    passages = res["passages"]
    assert 1 <= len(passages) <= 5
    assert all(p["case_id"] == res["selected_case_id"] for p in passages)
    assert len({p["chunk_id"] for p in passages}) == len(passages)
    assert all(p["page_or_para"] for p in passages)
    scores = [p["rrf_score"] for p in passages]
    assert scores == sorted(scores, reverse=True)


def test_q2_refused_cancellation_matches_only_refused_cancellation_case(tmp_path: Path) -> None:
    """Q2 selects Case 9202 (refused cancellation), distinct from 9203 (granted) and 9204 (bail grant refused)."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    res = retrieve_case_passages(
        "Find a case where the court refused to cancel bail.",
        chroma_dir=chroma_dir,
        top_k=5,
    )
    assert res["status"] == "ok"
    assert res["selected_case_id"] == "9202"
    passages = res["passages"]
    assert len(passages) == 4  # Fewer than 5 exist for Case 9202
    assert all(p["case_id"] == "9202" for p in passages)
    assert any("refused the request to cancel bail" in p["text"] for p in passages)
    scores = [p["rrf_score"] for p in passages]
    assert scores == sorted(scores, reverse=True)


def test_q3_and_scope_refusals_and_outcome_no_match(tmp_path: Path) -> None:
    """Q3 out-of-scope returns 0 results; unsupported outcome returns no_match."""
    chroma_dir = _build_fixture_db(
        tmp_path,
        [c for c in _sample_multi_case_chunks() if c["case_id"] == "9202"],
    )

    q3 = retrieve_case_passages(
        "Find a judgment about property registration fees.",
        chroma_dir=chroma_dir,
    )
    assert q3["status"] == "out_of_scope"
    assert q3["passages"] == []

    # Topic supported (Bail cancellation), but requested outcome (granted cancellation) has no verified case
    no_outcome = retrieve_case_passages(
        "Find a case where the court granted cancellation of bail.",
        chroma_dir=chroma_dir,
    )
    assert no_outcome["status"] == "no_match"
    assert no_outcome["passages"] == []

    assert classify_request("Will my brother get anticipatory bail?") .status == "out_of_scope"
    assert classify_request("Quiz me on regular bail").status == "out_of_scope"
    assert classify_request("Give me a bail quiz").status == "clarify_topic"
    assert classify_request("list of bail cancellation case").topic == "Bail cancellation"


def test_list_cancellation_query_and_exclude_case_ids_filter(tmp_path: Path) -> None:
    """Natural query 'list of bail cancellation case' works and exclude_case_ids filters Stage 1 cleanly."""
    chroma_dir = _build_fixture_db(tmp_path, _sample_multi_case_chunks())
    first = retrieve_case_passages("list of bail cancellation case", chroma_dir=chroma_dir, top_k=5)
    assert first["status"] == "ok"
    first_id = first["selected_case_id"]
    assert first_id in {"9202", "9203"}

    second = retrieve_case_passages(
        "list of bail cancellation case",
        chroma_dir=chroma_dir,
        top_k=5,
        exclude_case_ids={first_id},
    )
    assert second["status"] == "ok"
    assert second["selected_case_id"] != first_id
    assert second["selected_case_id"] in {"9202", "9203"}
