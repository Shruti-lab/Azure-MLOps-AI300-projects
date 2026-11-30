"""RAG retrieval side: load -> split -> index (idempotent) -> retrieve.

This file has no vendor-specific code. Which embeddings / vector store are used
(dev: FastEmbed + Chroma, production: Azure OpenAI + Azure AI Search) is decided
in providers.py.
"""

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from src.config import settings
from src.db.models import (
    DocumentRecord,
    DocumentRegistry,
    compute_version,
    create_doc_id,
    safe_doc_path,
)
from src.providers import delete_stale_versions, get_vectorstore, similarity_search

logger = logging.getLogger(__name__)

SUPPORTED_SUFFIXES = {".md", ".txt"}


# Internal, already-validated result -> dataclass (per AGENTS.md)
@dataclass
class RetrievedChunk:
    doc_id: str
    file_name: str
    content: str
    score: float  # cosine similarity: 1 = identical, 0 = unrelated (same meaning in dev and production)


@lru_cache
def get_registry() -> DocumentRegistry:
    # one registry per environment: dev (Chroma) and production (Azure) are separate stores
    return DocumentRegistry(Path(settings.vector_store_dir) / settings.environment / "registry.json")


# ---------- 1. load ----------
def load_document(relative_path: str, doc_id: str, version: str) -> list[Document]:
    file_path = safe_doc_path(settings.docs_dir, relative_path)  # blocks ../ tricks
    # Metadata key names match the Azure AI Search index fields (AZURE_STEPS.md section 5).
    # LangChain copies a metadata key into the index only when a field of that name exists.
    return [
        Document(
            page_content=file_path.read_text(encoding="utf-8"),
            metadata={
                "document_id": doc_id,
                "file_name": file_path.name,
                "blob_path": relative_path,
                "version": version,
            },
        )
    ]


# ---------- 2. split ----------
def split_documents(docs: list[Document]) -> list[Document]:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    return splitter.split_documents(docs)  # chunks inherit the document's metadata


# ---------- 3. index (idempotent) ----------
def ingest_documents() -> dict[str, str]:
    """Index every new/changed file in docs_dir. Returns {doc_id: status}.

    Atomicity guarantee:
    1. Split and embed first (no store side-effects yet).
    2. Write new-version chunks to the store.
    3. Delete stale chunks of previous versions.
    4. Only then mark the registry entry 'ready'.

    If step 2 or 3 raises, we delete the new-version chunks we just wrote
    (rollback by ID), so no partial content is ever left searchable. The
    registry is marked 'failed' and the previous version's chunks are
    untouched and still answering queries.
    """
    # Fail fast: in production this verifies the Azure index exists (and matches the
    # embedding model) and stops startup with a clear message if it does not.
    store = get_vectorstore()
    registry = get_registry()
    docs_root = Path(settings.docs_dir).resolve()
    results: dict[str, str] = {}

    for file_path in sorted(docs_root.iterdir()):
        if file_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue

        relative_path = file_path.name
        doc_id = create_doc_id(file_path.name)   # includes extension: guide.md != guide.txt
        version = compute_version(file_path)

        if not registry.needs_ingest(doc_id, version):
            results[doc_id] = "skipped"
            continue

        record = DocumentRecord(
            doc_id=doc_id,
            file_name=file_path.name,
            path=relative_path,
            version=version,
            status="uploaded",
            uploaded_at=datetime.now(timezone.utc),
        )
        record.mark("processing")
        registry.upsert(record)

        # Deterministic chunk IDs for this version; computed before any store writes.
        chunks = []
        chunk_ids: list[str] = []
        try:
            chunks = split_documents(load_document(relative_path, doc_id, version))
            if not chunks:
                raise ValueError("Document has no text")

            chunk_ids = [f"{doc_id}_{version}_{i}" for i in range(len(chunks))]

            # --- point of no return: store writes begin ---
            store.add_documents(chunks, ids=chunk_ids)
            delete_stale_versions(doc_id, version)
            # --- both succeeded; now make the version visible to queries ---
            record.mark("ready")
            results[doc_id] = "ready"

        except Exception:
            logger.error("Ingestion failed", extra={"doc_id": doc_id}, exc_info=True)
            # Roll back: remove any new-version chunks that were written before the
            # failure. This prevents incomplete content from being returned by queries.
            if chunk_ids:
                try:
                    store.delete(ids=chunk_ids)
                except Exception:
                    # Log the rollback failure separately; the original error is still
                    # propagated via the outer except.
                    logger.error(
                        "Chunk rollback failed; manual cleanup may be needed",
                        extra={"doc_id": doc_id, "chunk_count": len(chunk_ids)},
                        exc_info=True,
                    )
            record.mark("failed", "Document processing failed")
            results[doc_id] = "failed"
        finally:
            registry.upsert(record)

    return results


# ---------- 4. retrieve ----------
def retrieve(question: str) -> list[RetrievedChunk]:
    """Best chunks above the relevance threshold. Empty list = not enough evidence."""
    hits = similarity_search(question, settings.top_k)
    # scores only, never the question text; use these to tune RELEVANCE_THRESHOLD
    logger.info("Retrieval cosine scores: %s", [round(score, 3) for _, score in hits])
    return [
        RetrievedChunk(
            doc_id=doc.metadata["document_id"],
            file_name=doc.metadata["file_name"],
            content=doc.page_content,
            score=score,
        )
        for doc, score in hits
        if score >= settings.relevance_threshold
    ]
