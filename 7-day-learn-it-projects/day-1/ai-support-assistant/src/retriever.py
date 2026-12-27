"""RAG retrieval side: load -> split -> index (idempotent) -> retrieve.

This file has no vendor-specific code. Which embeddings / vector store are used
(dev: FastEmbed + Chroma, production: Azure OpenAI + Azure AI Search) is decided
in providers.py.

Two ways a document gets in:
- dev:        files in docs_dir are indexed at startup (ingest_documents).
- production: a user uploads a file (accept_upload) -> original saved to Blob and a
              metadata record written -> the blob-created event triggers
              ingest_blob, which parses, chunks, embeds and indexes it.
Both end in _index(), so rollback and versioning behave the same everywhere.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from functools import lru_cache, partial
from io import BytesIO
from pathlib import Path

from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter

from src.config import settings
from src.db.cosmos import CosmosRegistry
from src.db.models import (
    DocumentRecord,
    DocumentRegistry,
    compute_version,
    compute_version_bytes,
    create_doc_id,
    safe_doc_path,
    safe_file_name,
)
from src.providers import (
    delete_stale_versions,
    get_cosmos_registry,
    get_vectorstore,
    read_original,
    save_original,
    similarity_search,
)

logger = logging.getLogger(__name__)

SUPPORTED_SUFFIXES = {".md", ".txt"}  # files in docs_dir (dev)
UPLOAD_SUFFIXES = {".md", ".txt", ".pdf"}  # files users upload (production)


class DocumentRejected(ValueError):
    """The file cannot be used. The message is safe to show to the user."""


# Internal, already-validated result -> dataclass (per AGENTS.md)
@dataclass
class RetrievedChunk:
    doc_id: str
    file_name: str
    content: str
    score: float  # cosine similarity: 1 = identical, 0 = unrelated (same meaning in dev and production)
    page: int | None = None  # PDF page, when known


@lru_cache
def get_registry() -> DocumentRegistry | CosmosRegistry:
    if settings.is_production:
        return get_cosmos_registry()  # metadata per user in Cosmos DB
    # one registry per environment: dev (Chroma) and production (Azure) are separate stores
    return DocumentRegistry(
        Path(settings.vector_store_dir) / settings.environment / "registry.json"
    )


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


def _open_pdf(data: bytes):
    """Open a PDF and apply the safety limits. Raises DocumentRejected."""
    from pypdf import PdfReader

    try:
        reader = PdfReader(BytesIO(data))
        if reader.is_encrypted:
            raise DocumentRejected("Password-protected PDFs are not supported")
        if len(reader.pages) > settings.max_pdf_pages:
            raise DocumentRejected(
                f"PDF has too many pages (max {settings.max_pdf_pages})"
            )
    except DocumentRejected:
        raise
    except Exception:
        logger.warning("Unreadable PDF", exc_info=True)
        raise DocumentRejected("The PDF could not be read") from None
    return reader


def parse_document(data: bytes, record: DocumentRecord) -> list[Document]:
    """Turn an uploaded file into LangChain Documents (one per PDF page)."""
    base = {
        "document_id": record.doc_id,
        "file_name": record.file_name,
        "blob_path": record.path,
        "version": record.version,
        "owner": record.owner,
    }
    if record.format == "pdf":
        docs = []
        for number, page in enumerate(_open_pdf(data).pages, start=1):
            text = (page.extract_text() or "").strip()
            if text:
                docs.append(
                    Document(page_content=text, metadata={**base, "page": number})
                )
        if not docs:
            raise DocumentRejected(
                "The PDF has no readable text (scanned PDFs are not supported)"
            )
        return docs
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise DocumentRejected("Text files must be UTF-8") from None
    return [Document(page_content=text, metadata=base)]


# ---------- 2. split ----------
def split_documents(docs: list[Document]) -> list[Document]:
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
    )
    return splitter.split_documents(docs)  # chunks inherit the document's metadata


# ---------- 3. index (idempotent) ----------
def _index(record: DocumentRecord, load: Callable[[], list[Document]]) -> str:
    """Chunk, embed and index one document. Returns 'ready' or 'failed'.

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
    store = get_vectorstore()
    registry = get_registry()
    record.mark("processing")
    registry.upsert(record)

    # Deterministic chunk IDs for this version; computed before any store writes.
    chunk_ids: list[str] = []
    try:
        chunks = split_documents(load())
        if not chunks:
            raise DocumentRejected("Document has no text")

        chunk_ids = [
            f"{record.doc_id}_{record.version}_{i}" for i in range(len(chunks))
        ]

        # --- point of no return: store writes begin ---
        store.add_documents(chunks, ids=chunk_ids)
        delete_stale_versions(record.doc_id, record.version)
        # --- both succeeded; now make the version visible to queries ---
        record.mark("ready")
        return "ready"

    except Exception as exc:
        logger.exception("Ingestion failed", extra={"doc_id": record.doc_id})
        # Roll back: remove any new-version chunks that were written before the
        # failure. This prevents incomplete content from being returned by queries.
        if chunk_ids:
            try:
                store.delete(ids=chunk_ids)
            except Exception:
                # Log the rollback failure separately; the original error is still
                # propagated via the outer except.
                logger.exception(
                    "Chunk rollback failed; manual cleanup may be needed",
                    extra={"doc_id": record.doc_id, "chunk_count": len(chunk_ids)},
                )
        # Only our own, user-safe messages are stored; never raw exception text.
        record.mark(
            "failed",
            str(exc)
            if isinstance(exc, DocumentRejected)
            else "Document processing failed",
        )
        return "failed"
    finally:
        registry.upsert(record)


def ingest_documents() -> dict[str, str]:
    """Dev: index every new/changed file in docs_dir. Returns {doc_id: status}."""
    # Fail fast: in production this verifies the Azure index exists (and matches the
    # embedding model) and stops startup with a clear message if it does not.
    get_vectorstore()
    registry = get_registry()
    docs_root = Path(settings.docs_dir).resolve()
    results: dict[str, str] = {}

    for file_path in sorted(docs_root.iterdir()):
        if file_path.suffix.lower() not in SUPPORTED_SUFFIXES:
            continue

        relative_path = file_path.name
        doc_id = create_doc_id(
            file_path.name
        )  # includes extension: guide.md != guide.txt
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
            uploaded_at=datetime.now(UTC),
        )
        results[doc_id] = _index(
            record, partial(load_document, relative_path, doc_id, version)
        )

    return results


# ---------- 3b. production: upload, then event-driven ingest ----------
def validate_upload(file_name: str, data: bytes) -> tuple[str, str]:
    """Check an uploaded file. Returns (safe file name, format). Raises DocumentRejected."""
    try:
        name = safe_file_name(file_name)
    except ValueError:
        raise DocumentRejected("Invalid file name") from None
    suffix = Path(name).suffix.lower()
    if suffix not in UPLOAD_SUFFIXES:
        raise DocumentRejected("Only .pdf, .md and .txt files are supported")
    if not data:
        raise DocumentRejected("The file is empty")
    if len(data) > settings.max_upload_bytes:
        raise DocumentRejected("The file is too large")
    if suffix == ".pdf":
        if not data.startswith(b"%PDF-"):  # the extension alone is not trusted
            raise DocumentRejected("The file is not a PDF")
        _open_pdf(data)
    elif b"\x00" in data:
        raise DocumentRejected("The file is not a text file")
    return name, suffix.lstrip(".")


def accept_upload(owner: str, file_name: str, data: bytes) -> DocumentRecord:
    """Store the original in the user's own Blob folder and record it as 'uploaded'.

    Indexing happens later, when the blob-created event reaches ingest_blob().
    """
    name, fmt = validate_upload(file_name, data)
    doc_id = create_doc_id(name, owner)
    version = compute_version_bytes(data)
    registry = get_registry()

    existing = registry.get_doc(doc_id)
    if existing and existing.version == version and existing.status == "ready":
        return existing  # same file again: nothing to do

    record = DocumentRecord(
        doc_id=doc_id,
        file_name=name,
        path=f"{owner}/{doc_id}/{name}",  # documents/{user}/{doc_id}/{file}
        version=version,
        status="uploaded",
        uploaded_at=datetime.now(UTC),
        owner=owner,
        format=fmt,
    )
    registry.upsert(record)
    try:
        save_original(record.path, data)
    except Exception:
        logger.exception("Could not store original", extra={"doc_id": doc_id})
        record.mark("failed", "Could not store the file")
        registry.upsert(record)
        raise
    return record


def ingest_blob(blob_path: str) -> str:
    """Index the document behind a blob-created event. Safe to call twice.

    Returns 'ready', 'failed', 'skipped' (already indexed) or 'ignored' (not one of
    our documents). Uses the blob's real content hash as the version, so a redelivered
    event or a newer upload never creates duplicate chunks.
    """
    parts = blob_path.split("/")
    if len(parts) != 3:
        return "ignored"
    owner, doc_id, name = parts
    registry = get_registry()
    record = registry.get_doc(doc_id) if doc_id == create_doc_id(name, owner) else None
    if record is None or record.owner != owner or record.path != blob_path:
        logger.warning("Ignoring blob event for an unknown document")
        return "ignored"

    data = read_original(blob_path)
    version = compute_version_bytes(data)
    if not registry.needs_ingest(doc_id, version):
        return "skipped"

    record.version = version
    if record.status == "processing":  # an earlier attempt was interrupted
        record.mark("failed", "Processing was interrupted")
    return _index(record, partial(parse_document, data, record))


# ---------- 4. retrieve ----------
def retrieve(question: str, owner: str | None = None) -> list[RetrievedChunk]:
    """Best chunks above the relevance threshold. Empty list = not enough evidence.

    `owner` limits the search to one user's documents (production only)."""
    hits = similarity_search(question, settings.top_k, owner)
    # scores only, never the question text; use these to tune RELEVANCE_THRESHOLD
    logger.info("Retrieval cosine scores: %s", [round(score, 3) for _, score in hits])
    return [
        RetrievedChunk(
            doc_id=doc.metadata["document_id"],
            file_name=doc.metadata["file_name"],
            content=doc.page_content,
            score=score,
            page=int(doc.metadata["page"]) if doc.metadata.get("page") else None,
        )
        for doc, score in hits
        if score >= settings.relevance_threshold
    ]
