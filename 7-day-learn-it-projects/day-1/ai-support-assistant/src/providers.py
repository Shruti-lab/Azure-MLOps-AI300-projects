"""The ONLY file that knows about the dev/production switch.

dev        -> Groq chat + FastEmbed (local) embeddings + Chroma (local folder)
production -> Azure OpenAI chat/embeddings + the Azure AI Search index created in the Portal

Everything is exposed through LangChain interfaces (Embeddings, BaseChatModel, VectorStore),
so retriever.py and chain.py never import a vendor SDK.
"""

import logging
import os
from functools import lru_cache
from pathlib import Path

from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings
from langchain_core.language_models import BaseChatModel
from langchain_core.vectorstores import VectorStore
from pydantic import SecretStr

from src.config import settings

logger = logging.getLogger(__name__)

# Field names of the index created by hand in the Portal (AZURE_STEPS.md section 5).
# LangChain's defaults are id / content / content_vector / metadata. Azure accepts any
# names, so we only remap the two that differ (id and vector); content and metadata match.
INDEX_ID_FIELD = "chunk_id"
INDEX_VECTOR_FIELD = "contentVector"
INDEX_CONTENT_FIELD = "content"
INDEX_METADATA_FIELD = "metadata"
# Metadata keys that LangChain also writes as real, filterable top-level index fields
# (it does this only when the metadata key equals the index field name).
# `owner` is what keeps one user's documents out of another user's answers.
INDEX_EXTRA_FIELDS = ("document_id", "file_name", "blob_path", "version", "owner")


# ---------------------------------------------------------------- embeddings
class LocalEmbeddings(Embeddings):
    """LangChain Embeddings wrapper around FastEmbed (dev). Runs locally, no API key.

    Small custom class because langchain-community (the old home of FastEmbedEmbeddings)
    is sunset and there is no standalone langchain-fastembed package.
    """

    def __init__(self, model_name: str, cache_dir: str):
        from fastembed import TextEmbedding

        self._model = TextEmbedding(model_name=model_name, cache_dir=cache_dir)

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [v.tolist() for v in self._model.passage_embed(texts)]

    def embed_query(self, text: str) -> list[float]:
        return next(iter(self._model.query_embed(text))).tolist()


@lru_cache
def get_embeddings() -> Embeddings:
    if settings.is_production:
        from langchain_openai import AzureOpenAIEmbeddings

        return AzureOpenAIEmbeddings(
            azure_endpoint=settings.azure_openai_endpoint,
            api_key=settings.azure_openai_api_key,
            api_version=settings.azure_openai_api_version,
            azure_deployment=settings.azure_openai_embedding_deployment,
            timeout=30,
            max_retries=2,
        )
    # cache inside vector_store/ (gitignored); the default /tmp location gets wiped
    cache_dir = str(Path(settings.vector_store_dir) / "fastembed_cache")
    return LocalEmbeddings(settings.local_embedding_model, cache_dir)


# ---------------------------------------------------------------- chat model
@lru_cache
def get_chat_model() -> BaseChatModel:
    if settings.is_production:
        from langchain_openai import AzureChatOpenAI

        return AzureChatOpenAI(
            azure_endpoint=settings.azure_openai_endpoint,
            api_key=settings.azure_openai_api_key,
            api_version=settings.azure_openai_api_version,
            azure_deployment=settings.azure_openai_chat_deployment,
            temperature=0,
            timeout=30,
            max_retries=2,
        )
    from langchain_groq import ChatGroq

    return ChatGroq(
        model=settings.groq_chat_model,
        api_key=settings.groq_api_key,
        temperature=0,
        timeout=30,
        max_retries=2,
    )


# ---------------------------------------------------------------- vector store
def _verify_search_index(credential, expected_dims: int) -> None:
    """Read-only check. We NEVER create or change the index from code.

    Why: LangChain's AzureSearch silently creates a default index when the name is wrong,
    which would give an empty index and permanent "not enough evidence" answers.
    """
    from azure.core.exceptions import ResourceNotFoundError
    from azure.search.documents.indexes import SearchIndexClient

    name = settings.azure_search_index_name
    client = SearchIndexClient(settings.azure_search_endpoint, credential)
    try:
        index = client.get_index(name)
    except ResourceNotFoundError:
        raise RuntimeError(
            f"Azure AI Search index '{name}' does not exist. "
            "Create it in the Portal as described in AZURE_STEPS.md section 5."
        ) from None

    fields = {f.name: f for f in index.fields}
    required = [
        INDEX_ID_FIELD,
        INDEX_CONTENT_FIELD,
        INDEX_VECTOR_FIELD,
        INDEX_METADATA_FIELD,
        *INDEX_EXTRA_FIELDS,
    ]
    missing = [n for n in required if n not in fields]
    if missing:
        raise RuntimeError(
            f"Index '{name}' is missing fields: {', '.join(missing)}. "
            "Compare it with AZURE_STEPS.md section 5."
        )
    dims = fields[INDEX_VECTOR_FIELD].vector_search_dimensions
    if dims != expected_dims:
        raise RuntimeError(
            f"Index vector dimension {dims} does not match the embedding model ({expected_dims})."
        )


def _build_azure_store(embeddings: Embeddings) -> VectorStore:
    from azure.core.credentials import AzureKeyCredential
    from azure.search.documents.indexes.models import (
        SearchField,
        SearchFieldDataType,
        SimpleField,
    )
    from langchain_azure_ai.vectorstores.azuresearch import AzureSearch

    # API key if given (local use). Otherwise managed identity via DefaultAzureCredential (Azure).
    key = (
        settings.azure_search_api_key.get_secret_value()
        if settings.azure_search_api_key
        else None
    )
    if key:
        credential = AzureKeyCredential(key)
    else:
        from azure.identity import DefaultAzureCredential

        credential = DefaultAzureCredential()

    dims = len(embeddings.embed_query("dimension check"))
    _verify_search_index(credential, dims)  # raises if the index is missing or wrong

    # LangChain reads its field names from these env vars when the store is constructed.
    os.environ["AZURESEARCH_FIELDS_ID"] = INDEX_ID_FIELD
    os.environ["AZURESEARCH_FIELDS_CONTENT_VECTOR"] = INDEX_VECTOR_FIELD
    os.environ["AZURESEARCH_FIELDS_CONTENT"] = INDEX_CONTENT_FIELD
    os.environ["AZURESEARCH_FIELDS_TAG"] = INDEX_METADATA_FIELD

    # Only the NAMES matter here: LangChain uses this list to decide which metadata keys to
    # write as top-level fields. The index already exists, so it is never created from it.
    string = SearchFieldDataType.String
    fields = [
        SimpleField(name=INDEX_ID_FIELD, type=string, key=True),
        SimpleField(name=INDEX_CONTENT_FIELD, type=string),
        SearchField(
            name=INDEX_VECTOR_FIELD,
            type="Collection(Edm.Single)",
            searchable=True,
            vector_search_dimensions=dims,
            vector_search_profile_name="unused-index-already-exists",
        ),
        SimpleField(name=INDEX_METADATA_FIELD, type=string),
        *[SimpleField(name=n, type=string) for n in INDEX_EXTRA_FIELDS],
    ]
    return AzureSearch(
        azure_search_endpoint=settings.azure_search_endpoint,
        azure_search_key=key,
        index_name=settings.azure_search_index_name,
        embedding_function=embeddings,
        fields=fields,
        vector_search_dimensions=dims,
    )


@lru_cache
def get_vectorstore() -> VectorStore:
    embeddings = get_embeddings()
    if settings.is_production:
        return _build_azure_store(embeddings)

    from langchain_chroma import Chroma

    return Chroma(
        collection_name="support-chunks",
        embedding_function=embeddings,
        persist_directory=str(Path(settings.vector_store_dir) / settings.environment),
        # cosine -> relevance score equals cosine similarity (higher = more similar)
        collection_configuration={"hnsw": {"space": "cosine"}},
    )


def similarity_search(
    question: str, k: int, owner: str | None = None
) -> list[tuple[Document, float]]:
    """Top-k chunks with a score that means the SAME thing in dev and production:
    cosine similarity (1 = identical, 0 = unrelated).

    Production: only the caller's own chunks are searched (`owner` is required, so
    a missing filter fails closed instead of searching everybody's documents).
    Dev has no users and searches everything, as before.
    """
    if not settings.is_production:
        return get_vectorstore().similarity_search_with_relevance_scores(question, k=k)
    if not owner:
        raise ValueError("owner is required in production")
    hits = get_vectorstore().similarity_search_with_relevance_scores(
        question, k=k, filters=f"owner eq '{_odata(owner)}'"
    )
    # Azure returns 1 / (1 + cosine_distance) in the range 0.333..1.0 for cosine.
    # Convert back to plain cosine so one relevance_threshold works everywhere.
    return [(doc, 2.0 - 1.0 / score) for doc, score in hits]


def _odata(value: str) -> str:
    return value.replace("'", "''")


# ---------------------------------------------------------------- production only:
# originals in Blob Storage, metadata in Cosmos DB
def _azure_credential(key: SecretStr | None):
    """Account key when given (local use), otherwise managed identity."""
    if key and key.get_secret_value():
        return key.get_secret_value()
    from azure.identity import DefaultAzureCredential

    return DefaultAzureCredential()


@lru_cache
def _blob_container():
    from azure.storage.blob import BlobServiceClient

    service = BlobServiceClient(
        settings.azure_storage_account_url, credential=_azure_credential(None)
    )
    return service.get_container_client(settings.azure_storage_container)


def save_original(blob_path: str, data: bytes) -> None:
    """Store the uploaded file unchanged. Overwriting the same path makes a new
    version; keep blob versioning/soft delete on (AZURE_STEPS.md section 3)."""
    _blob_container().upload_blob(name=blob_path, data=data, overwrite=True, timeout=30)


def read_original(blob_path: str) -> bytes:
    return _blob_container().download_blob(blob_path, timeout=30).readall()


@lru_cache
def get_cosmos_registry():
    """Document metadata store. Fails at startup if the container is missing."""
    from azure.cosmos import CosmosClient

    from src.db.cosmos import CosmosRegistry

    client = CosmosClient(
        settings.azure_cosmos_endpoint,
        credential=_azure_credential(settings.azure_cosmos_key),
    )
    container = client.get_database_client(
        settings.azure_cosmos_database
    ).get_container_client(settings.azure_cosmos_container)
    container.read()  # raises if the database or container does not exist
    return CosmosRegistry(container)


_DELETE_BATCH = 500  # chunks deleted per Azure Search round-trip


def delete_stale_versions(doc_id: str, keep_version: str) -> None:
    """Remove ALL chunks of older versions of one document.

    Why batch + re-search instead of a single top=1000 call:
    - Azure AI Search's `top` parameter caps the TOTAL results returned.
      A document with more than `top` chunks in old versions would leave the
      excess stale chunks in the index permanently.
    - We delete in small batches and re-search after each batch.  If a delete
      call fails partway through, the next iteration finds and retries exactly
      the remaining stale records rather than skipping them.
    - Memory stays bounded: we never accumulate all IDs before deleting.
    """
    store = get_vectorstore()
    if settings.is_production:
        flt = (
            f"document_id eq '{_odata(doc_id)}' and version ne '{_odata(keep_version)}'"
        )
        while True:
            # Fetch one batch of stale IDs.  No `top` limit across iterations:
            # each call returns at most _DELETE_BATCH rows; the loop continues
            # until a call returns nothing.
            rows = list(
                store.client.search(
                    search_text="*",
                    filter=flt,
                    select=[INDEX_ID_FIELD],
                    top=_DELETE_BATCH,
                )
            )
            if not rows:
                break
            ids = [r[INDEX_ID_FIELD] for r in rows]
            store.client.delete_documents(documents=[{INDEX_ID_FIELD: i} for i in ids])
            logger.info(
                "Deleted stale chunks",
                extra={"doc_id": doc_id, "count": len(ids)},
            )
            if len(rows) < _DELETE_BATCH:
                # Fetched fewer than the batch size: no more pages exist.
                break
    else:
        # Chroma: get() returns all matching IDs in one call; no pagination needed.
        ids = store.get(
            where={
                "$and": [{"document_id": doc_id}, {"version": {"$ne": keep_version}}]
            }
        )["ids"]
        if ids:
            store.delete(ids=ids)
