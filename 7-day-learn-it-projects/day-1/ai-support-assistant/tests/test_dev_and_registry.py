"""Dev behaviour must not change, and the Cosmos registry must match the JSON one."""

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from src import retriever
from src.config import Settings, settings
from src.db.cosmos import CosmosRegistry
from src.db.models import DocumentRecord, create_doc_id
from tests.conftest import FakeContainer, make_pdf


# ---------------------------------------------------------------- dev unchanged
def test_dev_doc_ids_have_no_owner_prefix():
    assert create_doc_id("Azure Function 500.md") == "azure-function-500-md"
    assert create_doc_id("guide.md") != create_doc_id("guide.txt")
    assert create_doc_id("a.pdf", "tg-42") == "tg-42_a-pdf"


def test_dev_needs_no_access_code_or_user(store, client):
    assert settings.environment == "dev"
    assert client.get("/assistant/v1/docs").status_code == 200
    assert client.get("/healthz").status_code == 200


def test_dev_search_has_no_owner_filter(store):
    retriever.retrieve("anything")
    assert store.search_kwargs[-1] == {"filters": None}


def test_dev_has_no_upload_or_event_endpoints(store, client):
    r = client.post(
        "/assistant/v1/doc", files={"file": ("a.md", b"hello there", "text/plain")}
    )
    assert r.status_code == 404
    assert client.post("/events/blob", json=[]).status_code == 404


def test_dev_startup_indexes_docs_dir(store, monkeypatch, tmp_path):
    (tmp_path / "manual.md").write_text(
        "Press the red button to reset.", encoding="utf-8"
    )
    (tmp_path / "ignored.pdf").write_bytes(make_pdf(["not indexed in dev"]))
    monkeypatch.setattr(settings, "docs_dir", str(tmp_path))
    monkeypatch.setattr(settings, "vector_store_dir", str(tmp_path / "vs"))
    retriever.get_registry.cache_clear()
    try:
        assert retriever.ingest_documents() == {"manual-md": "ready"}
        assert retriever.ingest_documents() == {"manual-md": "skipped"}  # idempotent
        (rec,) = retriever.get_registry().list_docs()
        assert rec.owner is None and rec.doc_id == "manual-md"
    finally:
        retriever.get_registry.cache_clear()


# ---------------------------------------------------------------- settings
def _prod_values(**overrides):
    values = {
        "admin_email": "a@example.com",
        "environment": "production",
        "azure_openai_endpoint": "https://x.openai.azure.com",
        "azure_openai_api_key": "k",
        "azure_openai_api_version": "2024-10-21",
        "azure_openai_chat_deployment": "chat",
        "azure_openai_embedding_deployment": "emb",
        "azure_search_endpoint": "https://x.search.windows.net",
        "azure_storage_account_url": "https://x.blob.core.windows.net",
        "azure_cosmos_endpoint": "https://x.documents.azure.com:443/",
        "access_code": "a" * 16,
        "event_secret": "b" * 16,
    }
    values.update(overrides)
    return values


def test_production_requires_storage_cosmos_and_secrets():
    Settings(_env_file=None, **_prod_values())  # complete config is fine
    for missing in (
        "azure_storage_account_url",
        "azure_cosmos_endpoint",
        "access_code",
        "event_secret",
    ):
        with pytest.raises(ValidationError) as exc:
            Settings(_env_file=None, **_prod_values(**{missing: None}))
        assert missing in str(exc.value)


def test_short_secrets_are_rejected_without_echoing_them():
    with pytest.raises(ValidationError) as exc:
        Settings(_env_file=None, **_prod_values(access_code="short-secret"))
    assert "short-secret" not in str(exc.value)


def test_dev_does_not_require_production_settings():
    Settings(_env_file=None, admin_email="a@example.com", groq_api_key="k")


# ---------------------------------------------------------------- Cosmos registry
def _record(doc_id: str, owner: str | None, version: str = "v1") -> DocumentRecord:
    return DocumentRecord(
        doc_id=doc_id,
        file_name="a.md",
        path=f"{owner}/{doc_id}/a.md",
        version=version,
        status="uploaded",
        uploaded_at=datetime.now(UTC),
        owner=owner,
        format="md",
    )


def test_cosmos_registry_round_trip_and_owner_scoping():
    reg = CosmosRegistry(FakeContainer())
    reg.upsert(_record("tg-1_a-md", "tg-1"))
    reg.upsert(_record("tg-2_b-md", "tg-2"))

    got = reg.get_doc("tg-1_a-md")
    assert got is not None
    assert (got.owner, got.format, got.status) == ("tg-1", "md", "uploaded")
    assert isinstance(got.uploaded_at, datetime)

    assert [r.doc_id for r in reg.list_docs("tg-1")] == ["tg-1_a-md"]
    assert {r.doc_id for r in reg.list_docs()} == {"tg-1_a-md", "tg-2_b-md"}
    assert reg.get_doc("missing") is None


def test_cosmos_registry_needs_ingest_rules():
    reg = CosmosRegistry(FakeContainer())
    rec = _record("tg-1_a-md", "tg-1")
    assert reg.needs_ingest(rec.doc_id, "v1")  # unknown
    rec.mark("processing")
    rec.mark("ready")
    reg.upsert(rec)
    assert not reg.needs_ingest(rec.doc_id, "v1")  # same version, ready
    assert reg.needs_ingest(rec.doc_id, "v2")  # new content


def test_cosmos_registry_ignores_system_fields():
    container = FakeContainer()
    reg = CosmosRegistry(container)
    reg.upsert(_record("tg-1_a-md", "tg-1"))
    container.items["tg-1_a-md"].update({"_rid": "x", "_etag": "y", "_ts": 1})
    assert reg.get_doc("tg-1_a-md") is not None
