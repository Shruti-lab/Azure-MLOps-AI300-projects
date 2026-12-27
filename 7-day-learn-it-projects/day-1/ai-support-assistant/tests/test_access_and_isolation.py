"""Authentication, rate limits and user isolation (production path)."""

from src import chain, providers, retriever
from src.config import settings
from tests.conftest import ACCESS_CODE, EVENT_SECRET, headers
from tests.test_uploads import blob_created, upload


class _FakeChain:
    def invoke(self, _inputs):
        return "answer from the documents"


def _index_for(client, user: str, name: str, text: bytes) -> str:
    doc_id = f"{user}_{name.replace('.', '-')}"
    upload(client, name, text, user=user)
    blob_created(client, f"{user}/{doc_id}/{name}")
    return doc_id


# ---------------------------------------------------------------- authentication
def test_missing_or_wrong_access_code_is_401(prod, client):
    assert client.get("/assistant/v1/docs").status_code == 401
    assert (
        client.get("/assistant/v1/docs", headers=headers(code="wrong" * 5)).status_code
        == 401
    )
    assert (
        client.post("/assistant/v1/query", json={"question": "hi"}).status_code == 401
    )
    assert client.get("/assistant/v1/docs", headers=headers()).status_code == 200


def test_user_id_must_be_well_formed(prod, client):
    for bad in ("", "TG_1", "a b", "x" * 65, "../etc", "tg-1;drop"):
        r = client.get(
            "/assistant/v1/docs",
            headers={"X-Access-Code": ACCESS_CODE, "X-User-Id": bad},
        )
        assert r.status_code in (400, 401, 422), bad
    no_user = client.get("/assistant/v1/docs", headers={"X-Access-Code": ACCESS_CODE})
    assert no_user.status_code == 400


def test_health_and_metrics_stay_open(prod, client):
    assert client.get("/healthz").status_code == 200
    assert client.get("/metrics").status_code == 200


def test_event_endpoint_needs_its_own_secret(prod, client):
    assert blob_created(client, "tg-1/x/x.md", secret="wrong" * 5).status_code == 401
    # the bot's access code must not work for events
    assert blob_created(client, "tg-1/x/x.md", secret=ACCESS_CODE).status_code == 401
    assert blob_created(client, "tg-1/x/x.md", secret=EVENT_SECRET).status_code == 200


def test_event_grid_validation_handshake_is_echoed(prod, client):
    event = [
        {
            "id": "1",
            "eventType": "Microsoft.EventGrid.SubscriptionValidationEvent",
            "subject": "",
            "data": {"validationCode": "abc123"},
        }
    ]
    r = client.post("/events/blob", json=event)
    assert r.json() == {"validationResponse": "abc123"}


# ---------------------------------------------------------------- rate limits
def test_per_user_request_limit_returns_429_with_retry_after(prod, monkeypatch, client):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 3)
    for _ in range(3):
        assert (
            client.get("/assistant/v1/docs", headers=headers("tg-1")).status_code == 200
        )
    r = client.get("/assistant/v1/docs", headers=headers("tg-1"))
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) > 0
    # another user is not affected
    assert client.get("/assistant/v1/docs", headers=headers("tg-2")).status_code == 200


def test_upload_limit_is_separate_and_stricter(prod, monkeypatch, client):
    monkeypatch.setattr(settings, "upload_limit_per_hour", 2)
    assert upload(client, "a.md", b"first document").status_code == 202
    assert upload(client, "b.md", b"second document").status_code == 202
    assert upload(client, "c.md", b"third document").status_code == 429
    # normal requests still work
    assert client.get("/assistant/v1/docs", headers=headers()).status_code == 200


def test_limit_zero_turns_the_limiter_off(prod, client):
    for _ in range(100):
        assert client.get("/assistant/v1/docs", headers=headers()).status_code == 200


# ---------------------------------------------------------------- isolation
def test_users_only_list_and_read_their_own_documents(prod, client):
    a = _index_for(client, "tg-1", "alpha.md", b"alpha secret plan")
    b = _index_for(client, "tg-2", "bravo.md", b"bravo secret plan")
    mine = client.get("/assistant/v1/docs", headers=headers("tg-1")).json()
    assert [d["doc_id"] for d in mine] == [a]
    assert (
        client.get(f"/assistant/v1/doc/{a}", headers=headers("tg-1")).status_code == 200
    )
    # someone else's document looks exactly like a missing one
    other = client.get(f"/assistant/v1/doc/{b}", headers=headers("tg-1"))
    missing = client.get("/assistant/v1/doc/nope", headers=headers("tg-1"))
    assert other.status_code == missing.status_code == 404
    assert other.json() == missing.json()


def test_search_is_filtered_by_owner(prod, store, client):
    _index_for(client, "tg-1", "alpha.md", b"alpha secret plan")
    _index_for(client, "tg-2", "bravo.md", b"bravo secret plan")
    only_1 = retriever.retrieve("secret plan", owner="tg-1")
    assert [h.file_name for h in only_1] == ["alpha.md"]
    assert store.search_kwargs[-1]["filters"] == "owner eq 'tg-1'"


def test_one_users_question_is_never_answered_from_another_users_files(
    prod, monkeypatch, client
):
    monkeypatch.setattr(chain, "_chain", lambda: _FakeChain())
    _index_for(client, "tg-1", "alpha.md", b"alpha secret plan")
    _index_for(client, "tg-2", "bravo.md", b"bravo secret plan")

    r1 = client.post(
        "/assistant/v1/query", json={"question": "plan?"}, headers=headers("tg-1")
    ).json()
    assert [s["file_name"] for s in r1["sources"]] == ["alpha.md"]
    assert "bravo" not in str(r1)

    # a user with no documents gets a refusal, not somebody else's content
    r3 = client.post(
        "/assistant/v1/query", json={"question": "plan?"}, headers=headers("tg-3")
    ).json()
    assert r3["sufficient_evidence"] is False
    assert r3["sources"] == []


def test_search_fails_closed_without_an_owner(prod):
    import pytest

    with pytest.raises(ValueError):
        providers.similarity_search("anything", 4, None)


def test_owner_value_is_escaped_in_the_search_filter(prod, store):
    providers.similarity_search("q", 4, "o'brien")
    assert store.search_kwargs[-1]["filters"] == "owner eq 'o''brien'"
