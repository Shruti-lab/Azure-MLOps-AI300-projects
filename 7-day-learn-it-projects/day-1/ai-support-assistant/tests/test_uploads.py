"""Upload, PDF parsing, size cap and event-driven ingestion (production path)."""

import pytest
from pypdf import PdfWriter

from src import retriever
from src.config import settings
from src.retriever import DocumentRejected
from tests.conftest import EVENT_SECRET, headers, make_pdf

PREFIX = "/blobServices/default/containers/documents/blobs/"


def upload(
    client, name: str, data: bytes, user: str = "tg-1", ctype: str = "text/plain"
):
    return client.post(
        "/assistant/v1/doc", files={"file": (name, data, ctype)}, headers=headers(user)
    )


def blob_created(client, blob_path: str, secret: str = EVENT_SECRET):
    event = [
        {
            "id": "1",
            "eventType": "Microsoft.Storage.BlobCreated",
            "subject": PREFIX + blob_path,
            "data": {},
        }
    ]
    return client.post("/events/blob", json=event, headers={"X-Event-Secret": secret})


def test_upload_stores_original_in_users_own_folder(prod, blobs, client):
    r = upload(client, "Manual.md", b"# Reset\nHold the button.")
    assert r.status_code == 202
    body = r.json()
    assert body["doc_id"] == "tg-1_manual-md"
    assert body["status"] == "uploaded"
    assert body["format"] == "md"
    assert list(blobs) == ["tg-1/tg-1_manual-md/Manual.md"]
    # metadata row: doc id, owner, format, upload time
    row = prod.items["tg-1_manual-md"]
    assert row["owner"] == "tg-1" and row["format"] == "md" and row["uploaded_at"]


def test_blob_event_indexes_document_and_marks_ready(prod, store, client):
    upload(client, "a.md", b"The reset code is 4711.")
    assert blob_created(client, "tg-1/tg-1_a-md/a.md").status_code == 200
    doc = client.get("/assistant/v1/doc/tg-1_a-md", headers=headers()).json()
    assert doc["status"] == "ready"
    chunk = next(iter(store.docs.values()))
    assert chunk.metadata["owner"] == "tg-1"
    assert chunk.metadata["blob_path"] == "tg-1/tg-1_a-md/a.md"


def test_redelivered_event_does_not_duplicate_chunks(prod, store, client):
    upload(client, "a.md", b"The reset code is 4711.")
    blob_created(client, "tg-1/tg-1_a-md/a.md")
    count = len(store.docs)
    blob_created(client, "tg-1/tg-1_a-md/a.md")  # Event Grid retries
    assert len(store.docs) == count
    assert retriever.ingest_blob("tg-1/tg-1_a-md/a.md") == "skipped"


def test_pdf_pages_are_indexed_with_page_numbers(prod, store, client):
    pdf = make_pdf(["Alpha page one", "Bravo page two"])
    assert upload(client, "guide.pdf", pdf, ctype="application/pdf").status_code == 202
    blob_created(client, "tg-1/tg-1_guide-pdf/guide.pdf")
    pages = sorted(c.metadata["page"] for c in store.docs.values())
    assert pages == [1, 2]
    hits = retriever.retrieve("anything", owner="tg-1")
    assert {h.page for h in hits} == {1, 2}


def test_event_for_unknown_or_foreign_blob_is_ignored(prod, store, client):
    upload(client, "a.md", b"hello there friend")
    # path claims another owner: the record does not match, nothing is indexed
    assert retriever.ingest_blob("tg-2/tg-2_a-md/a.md") == "ignored"
    assert retriever.ingest_blob("tg-1/other/a.md") == "ignored"
    assert retriever.ingest_blob("not-a-document") == "ignored"
    assert store.docs == {}


@pytest.mark.parametrize(
    ("name", "data", "message"),
    [
        ("virus.exe", b"MZ....", "Only .pdf"),
        ("empty.md", b"", "empty"),
        ("fake.pdf", b"just text, not a pdf", "not a PDF"),
        ("bin.txt", b"abc\x00def", "not a text file"),
    ],
)
def test_bad_files_are_rejected_with_a_safe_message(
    prod, blobs, client, name, data, message
):
    r = upload(client, name, data)
    assert r.status_code == 422
    assert message in r.json()["detail"]
    assert blobs == {}  # nothing was stored


def test_encrypted_pdf_is_rejected(prod, blobs, client):
    writer = PdfWriter()
    writer.add_blank_page(100, 100)
    writer.encrypt("secret")
    import io

    buf = io.BytesIO()
    writer.write(buf)
    r = upload(client, "locked.pdf", buf.getvalue())
    assert r.status_code == 422
    assert "Password" in r.json()["detail"]


def test_pdf_with_too_many_pages_is_rejected(prod, monkeypatch, blobs, client):
    monkeypatch.setattr(settings, "max_pdf_pages", 1)
    r = upload(client, "long.pdf", make_pdf(["one", "two"]))
    assert r.status_code == 422
    assert "too many pages" in r.json()["detail"]


def test_pdf_without_text_fails_ingestion_with_a_clear_reason(prod, store, client):
    blank = PdfWriter()
    blank.add_blank_page(100, 100)
    import io

    buf = io.BytesIO()
    blank.write(buf)
    assert upload(client, "scan.pdf", buf.getvalue()).status_code == 202
    blob_created(client, "tg-1/tg-1_scan-pdf/scan.pdf")
    doc = client.get("/assistant/v1/doc/tg-1_scan-pdf", headers=headers()).json()
    assert doc["status"] == "failed"
    assert store.docs == {}  # no partial content is searchable


def test_size_limit_applies_before_and_after_reading(prod, monkeypatch, blobs, client):
    monkeypatch.setattr(settings, "max_upload_bytes", 100)
    # far over the cap: refused from Content-Length alone
    assert upload(client, "big.md", b"x" * 200_000).status_code == 413
    # slightly over the cap (inside the form overhead allowance): refused after reading
    assert upload(client, "big.md", b"x" * 101).status_code == 422
    assert blobs == {}


def test_file_name_cannot_escape_the_users_folder(prod, blobs, client):
    r = upload(client, "../../etc/passwd.md", b"root")
    assert r.status_code == 202
    (path,) = blobs
    assert path == "tg-1/tg-1_passwd-md/passwd.md"


def test_same_file_name_from_two_users_does_not_collide(prod, blobs, client):
    upload(client, "a.md", b"one", user="tg-1")
    upload(client, "a.md", b"two", user="tg-2")
    assert sorted(blobs) == ["tg-1/tg-1_a-md/a.md", "tg-2/tg-2_a-md/a.md"]


def test_blob_store_failure_marks_document_failed(prod, monkeypatch, client):
    def boom(path, data):
        raise RuntimeError("storage down")

    monkeypatch.setattr(retriever, "save_original", boom)
    r = upload(client, "a.md", b"hello there friend")
    assert r.status_code == 502
    assert "storage down" not in r.text  # no internals leak to the client
    assert prod.items["tg-1_a-md"]["status"] == "failed"


def test_unsupported_encoding_is_rejected_at_ingest(prod, store, client):
    upload(client, "latin.txt", "caf\xe9 au lait".encode("latin-1"))
    blob_created(client, "tg-1/tg-1_latin-txt/latin.txt")
    doc = client.get("/assistant/v1/doc/tg-1_latin-txt", headers=headers()).json()
    assert doc["status"] == "failed"


def test_validate_upload_returns_safe_name_and_format():
    assert retriever.validate_upload("My File (1).MD", b"text") == (
        "My_File_1_.MD",
        "md",
    )
    with pytest.raises(DocumentRejected):
        retriever.validate_upload("", b"text")
