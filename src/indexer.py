"""Phase 3: FastEmbed (BAAI/bge-small-en-v1.5, CPU) and persistent local ChromaDB indexing."""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

import chromadb
from fastembed import TextEmbedding

from src.chunker import CHUNKS_OUTPUT_PATH
from src.config import DATA_DIR

CHROMA_DIR = DATA_DIR / "chroma"
COLLECTION_NAME = "bailquiz_passages"
EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"
DEFAULT_BATCH_SIZE = 32
BM25_CORPUS_FILENAME = "bm25_corpus.json"
INDEX_MANIFEST_FILENAME = "index_manifest.json"

REQUIRED_CHUNK_FIELDS: tuple[str, ...] = (
    "chunk_id",
    "case_id",
    "chunk_index",
    "page_or_para",
    "text",
)


@lru_cache(maxsize=2)
def get_embedder(model_name: str = EMBEDDING_MODEL_NAME) -> TextEmbedding:
    """Load and cache the CPU ONNX FastEmbed model for consistent indexing and search."""
    return TextEmbedding(
        model_name=model_name,
        providers=["CPUExecutionProvider"],
    )


def load_and_validate_chunks(chunks_path: Path = CHUNKS_OUTPUT_PATH) -> list[dict[str, Any]]:
    """Read Phase 2 JSONL chunks and validate required schema fields."""
    if not chunks_path.is_file():
        raise FileNotFoundError(f"Chunks file not found: {chunks_path}")

    chunks: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for line_no, raw_line in enumerate(
        chunks_path.read_text(encoding="utf-8").splitlines(),
        start=1,
    ):
        if not raw_line.strip():
            continue
        rec = json.loads(raw_line)
        missing = [f for f in REQUIRED_CHUNK_FIELDS if f not in rec]
        if missing:
            raise ValueError(f"Line {line_no} missing required fields: {missing}")

        chunk_id = str(rec["chunk_id"]).strip()
        case_id = str(rec["case_id"]).strip()
        page_or_para = str(rec["page_or_para"]).strip()
        text = str(rec["text"]).strip()
        if not chunk_id or not case_id or not page_or_para or not text:
            raise ValueError(f"Line {line_no} contains blank required metadata or text.")
        if chunk_id in seen_ids:
            raise ValueError(f"Duplicate chunk_id in input: {chunk_id}")
        seen_ids.add(chunk_id)

        cleaned: dict[str, Any] = {
            "chunk_id": chunk_id,
            "case_id": case_id,
            "chunk_index": int(rec["chunk_index"]),
            "page_or_para": page_or_para,
            "text": text,
        }
        if rec.get("topic"):
            cleaned["topic"] = str(rec["topic"]).strip()
        chunks.append(cleaned)

    return chunks


def _build_metadata(chunk: dict[str, Any]) -> dict[str, str | int]:
    meta: dict[str, str | int] = {
        "case_id": chunk["case_id"],
        "chunk_index": int(chunk["chunk_index"]),
        "page_or_para": chunk["page_or_para"],
    }
    if chunk.get("topic"):
        meta["topic"] = str(chunk["topic"])
    return meta


def index_chunks(
    chunks_path: Path = CHUNKS_OUTPUT_PATH,
    chroma_dir: Path = CHROMA_DIR,
    collection_name: str = COLLECTION_NAME,
    model_name: str = EMBEDDING_MODEL_NAME,
    batch_size: int = DEFAULT_BATCH_SIZE,
) -> dict[str, Any]:
    """Embed eligible chunks in batches and upsert into persistent ChromaDB."""
    chunks = load_and_validate_chunks(chunks_path)
    chroma_dir.mkdir(parents=True, exist_ok=True)

    client = chromadb.PersistentClient(path=str(chroma_dir))
    collection = client.get_or_create_collection(
        name=collection_name,
        metadata={
            "hnsw:space": "cosine",
            "embedding_model": model_name,
        },
    )

    eligible_ids = [c["chunk_id"] for c in chunks]
    eligible_id_set = set(eligible_ids)

    if chunks:
        embedder = get_embedder(model_name)
        for start in range(0, len(chunks), batch_size):
            batch = chunks[start : start + batch_size]
            texts = [c["text"] for c in batch]
            embeddings = [vec.tolist() for vec in embedder.embed(texts)]
            collection.upsert(
                ids=[c["chunk_id"] for c in batch],
                embeddings=embeddings,
                documents=texts,
                metadatas=[_build_metadata(c) for c in batch],
            )

    existing_ids = set(collection.get(include=[])["ids"])
    stale_ids = sorted(existing_ids - eligible_id_set)
    if stale_ids:
        collection.delete(ids=stale_ids)

    stored_ids = set(collection.get(include=[])["ids"])
    stored_count = collection.count()
    ids_match = stored_ids == eligible_id_set

    # Save companion BM25 corpus for Phase 4 hybrid retrieval
    bm25_path = chroma_dir / BM25_CORPUS_FILENAME
    bm25_path.write_text(
        json.dumps(chunks, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )

    manifest = {
        "chunks_path": str(chunks_path),
        "chroma_dir": str(chroma_dir),
        "collection_name": collection_name,
        "embedding_model": model_name,
        "batch_size": batch_size,
        "input_chunk_count": len(chunks),
        "stored_count": stored_count,
        "stale_deleted_count": len(stale_ids),
        "ids_match": ids_match,
    }
    (chroma_dir / INDEX_MANIFEST_FILENAME).write_text(
        json.dumps(manifest, indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    return manifest


def smoke_search(
    query: str,
    chroma_dir: Path = CHROMA_DIR,
    collection_name: str = COLLECTION_NAME,
    model_name: str = EMBEDDING_MODEL_NAME,
    top_k: int = 3,
) -> list[dict[str, Any]]:
    """Run a vector similarity smoke search against persistent ChromaDB."""
    client = chromadb.PersistentClient(path=str(chroma_dir))
    collection = client.get_collection(name=collection_name)
    total = collection.count()
    if total == 0:
        return []

    embedder = get_embedder(model_name)
    query_vec = next(iter(embedder.embed([query]))).tolist()
    res = collection.query(
        query_embeddings=[query_vec],
        n_results=min(top_k, total),
        include=["documents", "metadatas", "distances"],
    )

    ids = res["ids"][0]
    docs = res["documents"][0]
    metas = res["metadatas"][0]
    dists = res["distances"][0]

    results: list[dict[str, Any]] = []
    for cid, doc, meta, dist in zip(ids, docs, metas, dists):
        excerpt = doc[:220] + ("..." if len(doc) > 220 else "")
        results.append(
            {
                "case_id": meta.get("case_id"),
                "chunk_id": cid,
                "page_or_para": meta.get("page_or_para"),
                "topic": meta.get("topic"),
                "excerpt": excerpt,
                "distance": round(float(dist), 4),
            }
        )
    return results


if __name__ == "__main__":
    summary = index_chunks()
    print("INDEX SUMMARY:")
    print(json.dumps(summary, indent=2))
    hits = smoke_search("Find passages explaining why the court refused a request to cancel bail.")
    print("SMOKE SEARCH RESULTS:")
    print(json.dumps(hits, indent=2))
