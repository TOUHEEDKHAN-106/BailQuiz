"""Phase 4: Two-stage single-case retrieval using ChromaDB + FastEmbed and BM25 with RRF."""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path
from typing import Any

import chromadb
from rank_bm25 import BM25Okapi

from src.indexer import CHROMA_DIR, COLLECTION_NAME, EMBEDDING_MODEL_NAME, get_embedder
from src.intent import (
    _GRANTED_CANCEL_RE,
    _REFUSED_CANCEL_RE,
    IntentResult,
    classify_student_intent,
)

RRF_K = 60
DEFAULT_TOP_K = 5


@lru_cache(maxsize=4)
def _get_chroma_client(chroma_dir_str: str) -> chromadb.PersistentClient:
    """Cache persistent ChromaDB client per directory path for faster queries."""
    return chromadb.PersistentClient(path=chroma_dir_str)


def _tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def classify_request(query: str) -> IntentResult:
    """Validate topic scope using the unified pre-retrieval intent classifier."""
    return classify_student_intent(query)


def _passage_confirms_outcome(text: str, requested_outcome: str) -> bool:
    """Verify outcome from passage text rather than relying on similarity score alone."""
    if requested_outcome == "refused_cancellation":
        return bool(_REFUSED_CANCEL_RE.search(text))
    if requested_outcome == "granted_cancellation":
        return bool(_GRANTED_CANCEL_RE.search(text))
    return True


def _load_case_chunks_from_collection(
    collection: chromadb.Collection,
    topic: str,
) -> dict[str, list[dict[str, Any]]]:
    """Group stored verified passages by case_id for the requested topic."""
    res = collection.get(
        where={"topic": topic},
        include=["documents", "metadatas"],
    )
    grouped: dict[str, list[dict[str, Any]]] = {}
    for cid, doc, meta in zip(res["ids"], res["documents"], res["metadatas"]):
        case_id = str(meta["case_id"])
        grouped.setdefault(case_id, []).append(
            {
                "chunk_id": cid,
                "case_id": case_id,
                "chunk_index": int(meta["chunk_index"]),
                "page_or_para": str(meta["page_or_para"]),
                "topic": str(meta.get("topic", topic)),
                "text": str(doc),
            }
        )
    for case_id in grouped:
        grouped[case_id].sort(key=lambda c: c["chunk_index"])
    return grouped


def _select_case_id(
    query_vec: list[float],
    collection: chromadb.Collection,
    case_map: dict[str, list[dict[str, Any]]],
    topic: str,
    requested_outcome: str | None,
    exclude_case_ids: set[str] | None = None,
) -> str | None:
    """Stage 1: Select one verified case_id matching topic and any requested outcome."""
    excluded = exclude_case_ids or set()
    eligible_ids = [cid for cid in sorted(case_map) if cid not in excluded]
    if not eligible_ids:
        return None

    # Rank candidate chunks by semantic relevance within topic (excluding already-tried cases)
    total_topic_chunks = sum(len(case_map[cid]) for cid in eligible_ids)
    n_res = min(max(total_topic_chunks, 1), 25)
    if len(eligible_ids) == 1:
        where_filter: dict[str, Any] = {"$and": [{"topic": topic}, {"case_id": eligible_ids[0]}]}
    else:
        where_filter = {"$and": [{"topic": topic}, {"case_id": {"$in": eligible_ids}}]}
    hits = collection.query(
        query_embeddings=[query_vec],
        where=where_filter,
        n_results=n_res,
        include=["metadatas"],
    )

    ordered_case_ids: list[str] = []
    for meta in hits["metadatas"][0]:
        cid = str(meta["case_id"])
        if cid in eligible_ids and cid not in ordered_case_ids:
            ordered_case_ids.append(cid)
    for cid in eligible_ids:
        if cid not in ordered_case_ids:
            ordered_case_ids.append(cid)

    # Prefer cases with >= 3 chunks (or >= 2) when available so 3 distinct Q&As are well-supported
    rich_ids = [cid for cid in ordered_case_ids if len(case_map[cid]) >= 3]
    medium_ids = [cid for cid in ordered_case_ids if len(case_map[cid]) == 2]
    short_ids = [cid for cid in ordered_case_ids if len(case_map[cid]) < 2]
    prioritized_ids = rich_ids + medium_ids + short_ids

    if requested_outcome is None:
        return prioritized_ids[0]

    for cid in prioritized_ids:
        if any(_passage_confirms_outcome(ch["text"], requested_outcome) for ch in case_map[cid]):
            return cid
    return None


def _rank_single_case_rrf(
    query: str,
    query_vec: list[float],
    collection: chromadb.Collection,
    case_id: str,
    case_chunks: list[dict[str, Any]],
    top_k: int = DEFAULT_TOP_K,
    rrf_k: int = RRF_K,
) -> list[dict[str, Any]]:
    """Stage 2: Rank passages strictly inside one case_id using ChromaDB + BM25 RRF."""
    if not case_chunks:
        return []

    # 1) ChromaDB semantic ranking restricted strictly to case_id
    chroma_res = collection.query(
        query_embeddings=[query_vec],
        where={"case_id": case_id},
        n_results=len(case_chunks),
        include=["documents", "metadatas", "distances"],
    )
    chroma_ranks: dict[str, int] = {}
    for rank_idx, chunk_id in enumerate(chroma_res["ids"][0], start=1):
        chroma_ranks[chunk_id] = rank_idx

    # 2) BM25 keyword ranking restricted strictly to case_chunks
    tokenized_docs = [_tokenize(c["text"]) for c in case_chunks]
    tokenized_query = _tokenize(query)
    bm25_ranks: dict[str, int] = {}
    if tokenized_query and any(tokenized_docs):
        bm25 = BM25Okapi(tokenized_docs)
        scores = bm25.get_scores(tokenized_query)
        scored_pairs = sorted(
            [
                (float(score), c["chunk_index"], c["chunk_id"])
                for score, c in zip(scores, case_chunks)
                if float(score) > 0.0
            ],
            key=lambda item: (-item[0], item[1]),
        )
        for rank_idx, (_, _, chunk_id) in enumerate(scored_pairs, start=1):
            bm25_ranks[chunk_id] = rank_idx

    # 3) Combine via Reciprocal Rank Fusion: sum(1 / (60 + rank))
    scored_passages: list[dict[str, Any]] = []
    for chunk in case_chunks:
        cid = chunk["chunk_id"]
        c_rank = chroma_ranks.get(cid)
        b_rank = bm25_ranks.get(cid)
        rrf_score = (1.0 / (rrf_k + c_rank) if c_rank is not None else 0.0) + (
            1.0 / (rrf_k + b_rank) if b_rank is not None else 0.0
        )
        excerpt = chunk["text"][:200] + ("..." if len(chunk["text"]) > 200 else "")
        scored_passages.append(
            {
                "chunk_id": cid,
                "case_id": case_id,
                "chunk_index": chunk["chunk_index"],
                "page_or_para": chunk["page_or_para"],
                "topic": chunk["topic"],
                "rrf_score": round(rrf_score, 6),
                "chroma_rank": c_rank,
                "bm25_rank": b_rank,
                "excerpt": excerpt,
                "text": chunk["text"],
            }
        )

    scored_passages.sort(
        key=lambda p: (
            -p["rrf_score"],
            p["chroma_rank"] if p["chroma_rank"] is not None else 9999,
            p["chunk_index"],
        )
    )
    selected = scored_passages[:top_k]
    for idx, item in enumerate(selected, start=1):
        item["rank"] = idx
    return selected


def retrieve_case_passages(
    query: str,
    chroma_dir: Path = CHROMA_DIR,
    collection_name: str = COLLECTION_NAME,
    model_name: str = EMBEDDING_MODEL_NAME,
    top_k: int = DEFAULT_TOP_K,
    exclude_case_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Validate intent, select one verified case, and return up to top_k RRF-ranked passages."""
    intent = classify_request(query)
    if intent.status != "valid" or intent.topic is None:
        return {
            "query": query,
            "status": intent.status,
            "topic": None,
            "selected_case_id": None,
            "message": intent.message,
            "passages": [],
        }

    client = _get_chroma_client(str(chroma_dir))
    try:
        collection = client.get_collection(name=collection_name)
    except Exception:
        return {
            "query": query,
            "status": "no_match",
            "topic": intent.topic,
            "selected_case_id": None,
            "message": "No verified quiz is available for this topic yet.",
            "passages": [],
        }

    if collection.count() == 0:
        return {
            "query": query,
            "status": "no_match",
            "topic": intent.topic,
            "selected_case_id": None,
            "message": "No verified quiz is available for this topic yet.",
            "passages": [],
        }

    case_map = _load_case_chunks_from_collection(collection, intent.topic)
    if not case_map:
        return {
            "query": query,
            "status": "no_match",
            "topic": intent.topic,
            "selected_case_id": None,
            "message": "No verified quiz is available for this topic yet.",
            "passages": [],
        }

    embedder = get_embedder(model_name)
    query_vec = next(iter(embedder.embed([query]))).tolist()

    selected_case_id = _select_case_id(
        query_vec=query_vec,
        collection=collection,
        case_map=case_map,
        topic=intent.topic,
        requested_outcome=intent.requested_outcome,
        exclude_case_ids=exclude_case_ids,
    )
    if selected_case_id is None:
        return {
            "query": query,
            "status": "no_match",
            "topic": intent.topic,
            "selected_case_id": None,
            "message": "No verified quiz is available for this topic yet.",
            "passages": [],
        }

    passages = _rank_single_case_rrf(
        query=query,
        query_vec=query_vec,
        collection=collection,
        case_id=selected_case_id,
        case_chunks=case_map[selected_case_id],
        top_k=top_k,
    )
    return {
        "query": query,
        "status": "ok",
        "topic": intent.topic,
        "selected_case_id": selected_case_id,
        "message": f"Retrieved {len(passages)} passage(s) from Case {selected_case_id}.",
        "passages": passages,
    }
