"""Unit-test fixtures. No network, no Azure, no LLM: stores are in-memory fakes.

Run from the project root:  python -m pytest tests/ -v
(evals/ is a separate suite that needs the live API.)
"""

import os
import re

# Settings() is built when src.config is imported, so set the required values first.
os.environ.setdefault("ADMIN_EMAIL", "test@example.com")
os.environ.setdefault("GROQ_API_KEY", "test-key-not-real")
os.environ["ENVIRONMENT"] = "dev"

import pytest
from fastapi.testclient import TestClient
from langchain_core.documents import Document
from pydantic import SecretStr

from src import (
    providers,
    retriever,
)
from src.config import settings
from src.main import app
from src.security import limiter

ACCESS_CODE = "test-access-code-0123456789"
EVENT_SECRET = "test-event-secret-0123456789"


def make_pdf(pages: list[str]) -> bytes:
    """A tiny valid PDF with one line of text per page (no PDF library needed)."""
    objects: list[bytes] = [b"<< /Type /Catalog /Pages 2 0 R >>"]
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(pages)))
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(pages)} >>".encode())
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    for i, text in enumerate(pages):
        content_id = 5 + 2 * i
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 200] "
            f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content_id} 0 R >>".encode()
        )
        stream = f"BT /F1 12 Tf 20 100 Td ({text}) Tj ET".encode()
        objects.append(
            b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream"
        )
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for n, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += b"%d 0 obj\n" % n + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    for off in offsets:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


class FakeContainer:
    """Just enough of a Cosmos DB container for CosmosRegistry."""

    def __init__(self) -> None:
        self.items: dict[str, dict] = {}

    def upsert_item(self, item: dict) -> None:
        self.items[item["id"]] = dict(item)

    def query_items(self, query, parameters=None, partition_key=None, **_):
        rows = list(self.items.values())
        if partition_key is not None:
            rows = [r for r in rows if r["owner"] == partition_key]
        if "c.id = @id" in query:
            wanted = parameters[0]["value"]
            rows = [r for r in rows if r["id"] == wanted]
        return iter(rows)


class FakeStore:
    """In-memory vector store. Search returns every chunk that passes the owner filter
    (score 1.0 = identical), so the tests check isolation, not ranking."""

    def __init__(self) -> None:
        self.docs: dict[str, Document] = {}
        self.search_kwargs: list[dict] = []

    def add_documents(self, chunks, ids):
        for chunk, chunk_id in zip(chunks, ids, strict=True):
            self.docs[chunk_id] = chunk

    def delete(self, ids):
        for chunk_id in ids:
            self.docs.pop(chunk_id, None)

    def similarity_search_with_relevance_scores(self, question, k, filters=None):
        self.search_kwargs.append({"filters": filters})
        rows = list(self.docs.values())
        if filters:
            owner = re.fullmatch(r"owner eq '(.*)'", filters).group(1)
            rows = [d for d in rows if d.metadata.get("owner") == owner]
        return [(d, 1.0) for d in rows[:k]]


@pytest.fixture
def store(monkeypatch):
    fake = FakeStore()
    monkeypatch.setattr(providers, "get_vectorstore", lambda: fake)
    monkeypatch.setattr(retriever, "get_vectorstore", lambda: fake)
    monkeypatch.setattr(retriever, "delete_stale_versions", lambda *a, **k: None)
    return fake


@pytest.fixture
def blobs(monkeypatch):
    saved: dict[str, bytes] = {}
    monkeypatch.setattr(retriever, "save_original", saved.__setitem__)
    monkeypatch.setattr(retriever, "read_original", saved.__getitem__)
    return saved


@pytest.fixture
def prod(monkeypatch, store, blobs):
    """ENVIRONMENT=production with fake Blob, Cosmos and search."""
    container = FakeContainer()
    from src.db.cosmos import CosmosRegistry

    monkeypatch.setattr(settings, "environment", "production")
    monkeypatch.setattr(settings, "access_code", SecretStr(ACCESS_CODE))
    monkeypatch.setattr(settings, "event_secret", SecretStr(EVENT_SECRET))
    monkeypatch.setattr(settings, "rate_limit_per_minute", 0)
    monkeypatch.setattr(settings, "upload_limit_per_hour", 0)
    monkeypatch.setattr(
        retriever, "get_cosmos_registry", lambda: CosmosRegistry(container)
    )
    retriever.get_registry.cache_clear()
    limiter.reset()
    yield container
    retriever.get_registry.cache_clear()
    limiter.reset()


@pytest.fixture
def client():
    return TestClient(app)  # no `with`: skips the startup ingest


def headers(user: str = "tg-1", code: str = ACCESS_CODE) -> dict[str, str]:
    return {"X-Access-Code": code, "X-User-Id": user}
