"""Telegram webhook adapter (production only). No network: Telegram calls are faked."""

import io
import logging
from dataclasses import dataclass, field

import httpx
import pytest
from pydantic import SecretStr, ValidationError
from pypdf import PdfWriter

from src import chain, retriever, telegram
from src.config import Settings, settings
from tests.conftest import make_pdf
from tests.test_dev_and_registry import _prod_values
from tests.test_uploads import blob_created

BOT_TOKEN = "123456:ABC-fake-bot-token-for-tests"
WEBHOOK_SECRET = "tg_webhook-secret_0123456789"
HEADER = "X-Telegram-Bot-Api-Secret-Token"


@dataclass
class FakeTelegram:
    """What the bot "sent" to users, and the files users "uploaded"."""

    sent: list[tuple[int, str]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)


class _FakeChain:
    def invoke(self, _inputs):
        return "answer from the documents"


@pytest.fixture
def bot(prod, monkeypatch):
    """Production with the Telegram bot switched on, and Telegram itself faked."""
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr(BOT_TOKEN))
    monkeypatch.setattr(settings, "telegram_webhook_secret", SecretStr(WEBHOOK_SECRET))
    monkeypatch.setattr(settings, "telegram_allowed_user_ids", "1,2")
    monkeypatch.setattr(chain, "_chain", lambda: _FakeChain())
    telegram.recent_updates.clear()

    fake = FakeTelegram()
    monkeypatch.setattr(
        telegram, "send_message", lambda chat, text: fake.sent.append((chat, text))
    )
    monkeypatch.setattr(
        telegram, "download_file", lambda file_id, max_bytes: fake.files[file_id]
    )
    return fake


_next_id = iter(range(1, 10_000))


def message(
    user: int = 1,
    text: str | None = None,
    document: dict | None = None,
    chat_type: str = "private",
):
    msg = {
        "message_id": 1,
        "from": {"id": user, "is_bot": False},
        "chat": {"id": user, "type": chat_type},
    }
    if text is not None:
        msg["text"] = text
    if document is not None:
        msg["document"] = document
    return {"update_id": next(_next_id), "message": msg}


def send(client, payload, secret: str | None = WEBHOOK_SECRET):
    headers = {HEADER: secret} if secret else {}
    return client.post("/telegram/webhook", json=payload, headers=headers)


def doc(name: str, file_id: str = "f1", size: int | None = None) -> dict:
    return {"file_id": file_id, "file_name": name, "file_size": size}


# ---------------------------------------------------------------- who may call it
def test_webhook_needs_telegrams_secret_header(bot, client):
    assert send(client, message(text="hi"), secret=None).status_code == 401
    assert send(client, message(text="hi"), secret="wrong" * 6).status_code == 401
    assert bot.sent == []
    assert send(client, message(text="hi")).status_code == 200


def test_the_bot_token_is_not_accepted_as_the_webhook_secret(bot, client):
    assert send(client, message(text="hi"), secret=BOT_TOKEN).status_code == 401


def test_webhook_does_not_exist_in_dev(store, client):
    assert settings.environment == "dev"
    assert send(client, message(text="hi")).status_code == 404


def test_webhook_does_not_exist_without_a_bot_token(prod, client):
    assert send(client, message(text="hi")).status_code == 404


def test_only_allowed_telegram_users_get_service(bot, client):
    send(client, message(user=99, text="what is the code?"))
    assert bot.sent == [(99, "Sorry, this assistant is private.")]
    assert prod_docs(client) == []  # and nothing was stored for them


def prod_docs(client):
    return retriever.get_registry().list_docs("tg-99")


def test_star_allows_everyone(bot, client, monkeypatch):
    monkeypatch.setattr(settings, "telegram_allowed_user_ids", "*")
    send(client, message(user=99, text="/help"))
    assert "Send me a PDF" in bot.sent[0][1]


def test_group_chats_and_bots_are_ignored(bot, client):
    send(client, message(text="hi", chat_type="group"))
    bot_msg = message(text="hi")
    bot_msg["message"]["from"]["is_bot"] = True
    send(client, bot_msg)
    send(client, {"update_id": 5, "edited_message": {"message_id": 1}})  # not a message
    send(client, {"nonsense": True})  # malformed
    assert bot.sent == []


def test_a_repeated_update_is_handled_once(bot, client):
    update = message(text="/help")
    send(client, update)
    send(client, update)  # Telegram retry
    assert len(bot.sent) == 1


# ---------------------------------------------------------------- upload through chat
def test_sending_a_file_stores_it_in_the_users_folder_and_acknowledges(
    bot, client, blobs
):
    bot.files["f1"] = b"The reset code is 4711."
    send(client, message(user=1, document=doc("Manual.md")))
    assert list(blobs) == ["tg-1/tg-1_manual-md/Manual.md"]
    assert "will message you when it is ready" in bot.sent[-1][1]
    (record,) = retriever.get_registry().list_docs("tg-1")
    assert record.status == "uploaded" and record.owner == "tg-1"


def test_user_is_told_when_the_document_is_ready(bot, client):
    bot.files["f1"] = b"The reset code is 4711."
    send(client, message(user=1, document=doc("Manual.md")))
    blob_created(client, "tg-1/tg-1_manual-md/Manual.md")
    assert bot.sent[-1] == (1, "Manual.md is ready. Ask me anything about it.")


def test_user_is_told_why_a_document_failed(bot, client):
    blank = PdfWriter()
    blank.add_blank_page(100, 100)
    buf = io.BytesIO()
    blank.write(buf)
    bot.files["f1"] = buf.getvalue()
    send(client, message(user=1, document=doc("scan.pdf")))
    blob_created(client, "tg-1/tg-1_scan-pdf/scan.pdf")
    chat, text = bot.sent[-1]
    assert chat == 1
    assert "could not process scan.pdf" in text and "no readable text" in text


def test_a_redelivered_event_does_not_message_the_user_twice(bot, client):
    bot.files["f1"] = b"The reset code is 4711."
    send(client, message(user=1, document=doc("a.md")))
    blob_created(client, "tg-1/tg-1_a-md/a.md")
    sent = len(bot.sent)
    blob_created(client, "tg-1/tg-1_a-md/a.md")
    assert len(bot.sent) == sent


def test_rejected_files_get_a_friendly_reason(bot, client, blobs):
    bot.files["f1"] = b"MZ not a document"
    send(client, message(document=doc("virus.exe")))
    assert (
        bot.sent[-1][1]
        == "I could not use that file: Only .pdf, .md and .txt files are supported."
    )
    bot.files["f2"] = b"just words"
    send(client, message(document=doc("fake.pdf", "f2")))
    assert "not a PDF" in bot.sent[-1][1]
    assert blobs == {}


def test_a_file_over_the_size_limit_is_refused_before_download(
    bot, client, monkeypatch
):
    monkeypatch.setattr(settings, "max_upload_bytes", 100)
    send(client, message(document=doc("big.md", size=101)))
    assert "too large" in bot.sent[-1][1]


def test_upload_rate_limit_applies_through_the_bot(bot, client, monkeypatch):
    monkeypatch.setattr(settings, "upload_limit_per_hour", 1)
    bot.files["f1"] = b"first document text"
    bot.files["f2"] = b"second document text"
    send(client, message(document=doc("a.md", "f1")))
    send(client, message(document=doc("b.md", "f2")))
    assert "too many files" in bot.sent[-1][1]


def test_message_rate_limit_applies_through_the_bot(bot, client, monkeypatch):
    monkeypatch.setattr(settings, "rate_limit_per_minute", 2)
    for _ in range(3):
        send(client, message(text="/help"))
    assert "too fast" in bot.sent[-1][1]
    send(client, message(user=2, text="/help"))  # another user is not affected
    assert "too fast" not in bot.sent[-1][1]


# ---------------------------------------------------------------- questions and isolation
def test_questions_are_answered_from_the_users_own_documents_only(bot, client):
    bot.files["fa"] = b"alpha secret plan"
    bot.files["fb"] = b"bravo secret plan"
    send(client, message(user=1, document=doc("alpha.md", "fa")))
    send(client, message(user=2, document=doc("bravo.md", "fb")))
    blob_created(client, "tg-1/tg-1_alpha-md/alpha.md")
    blob_created(client, "tg-2/tg-2_bravo-md/bravo.md")

    send(client, message(user=1, text="what is the plan?"))
    chat, answer = bot.sent[-1]
    assert chat == 1
    assert "alpha.md" in answer and "bravo" not in answer

    send(client, message(user=2, text="what is the plan?"))
    assert "bravo.md" in bot.sent[-1][1] and "alpha" not in bot.sent[-1][1]


def test_a_user_with_no_documents_gets_a_refusal_not_someone_elses_content(bot, client):
    bot.files["fa"] = b"alpha secret plan"
    send(client, message(user=1, document=doc("alpha.md", "fa")))
    blob_created(client, "tg-1/tg-1_alpha-md/alpha.md")
    send(client, message(user=2, text="what is the plan?"))
    assert bot.sent[-1] == (2, "I don't know based on the available documents.")


def test_pdf_answers_cite_the_page(bot, client):
    bot.files["f1"] = make_pdf(["Alpha page one"])
    send(client, message(document=doc("guide.pdf")))
    blob_created(client, "tg-1/tg-1_guide-pdf/guide.pdf")
    send(client, message(text="alpha?"))
    assert "guide.pdf (page 1)" in bot.sent[-1][1]


def test_docs_command_lists_only_my_documents(bot, client):
    send(client, message(user=1, text="/docs"))
    assert "not uploaded any documents" in bot.sent[-1][1]
    bot.files["fa"] = b"alpha secret plan"
    bot.files["fb"] = b"bravo secret plan"
    send(client, message(user=1, document=doc("alpha.md", "fa")))
    send(client, message(user=2, document=doc("bravo.md", "fb")))
    send(client, message(user=1, text="/docs"))
    assert "alpha.md: uploaded" in bot.sent[-1][1] and "bravo" not in bot.sent[-1][1]


def test_commands_with_the_bot_name_work(bot, client):
    send(client, message(text="/docs@my_support_bot"))
    assert "not uploaded any documents" in bot.sent[-1][1]


def test_overlong_questions_are_refused(bot, client):
    send(client, message(text="x" * 1001))
    assert "under 1000 characters" in bot.sent[-1][1]


def test_an_internal_error_is_not_shown_to_the_user(bot, client, monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("cosmos key=SECRET-VALUE")

    monkeypatch.setattr(telegram, "answer_question", boom)
    send(client, message(text="hello there"))
    assert bot.sent[-1][1] == "Something went wrong. Please try again in a moment."
    assert "SECRET-VALUE" not in bot.sent[-1][1]


# ---------------------------------------------------------------- the bot token
def test_telegram_failures_never_log_the_bot_token(prod, monkeypatch, caplog):
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr(BOT_TOKEN))

    def fail(url, **_kw):  # httpx puts the URL, and so the token, in its errors
        raise httpx.ConnectError(f"connection failed for {url}")

    monkeypatch.setattr(httpx, "post", fail)
    with caplog.at_level(logging.DEBUG):
        telegram.send_message(1, "hello")
        with pytest.raises(telegram.TelegramError) as exc:
            telegram.download_file("f1", 100)
    assert BOT_TOKEN not in caplog.text
    assert BOT_TOKEN not in str(exc.value)
    assert (
        exc.value.__cause__ is None
    )  # "from None": the httpx error (with the URL) is dropped


def test_telegram_file_paths_are_validated(prod, monkeypatch):
    monkeypatch.setattr(settings, "telegram_bot_token", SecretStr(BOT_TOKEN))

    class Reply:
        def raise_for_status(self):
            pass

        def json(self):
            return {"result": {"file_path": "../../etc/passwd"}}

    monkeypatch.setattr(httpx, "post", lambda *a, **k: Reply())
    with pytest.raises(telegram.TelegramError):
        telegram.download_file("f1", 100)


# ---------------------------------------------------------------- settings
def test_bot_settings_are_validated_without_echoing_values():
    ok = _prod_values(
        telegram_bot_token=BOT_TOKEN,
        telegram_webhook_secret=WEBHOOK_SECRET,
        telegram_allowed_user_ids="1, 2",
    )
    assert Settings(_env_file=None, **ok).telegram_enabled
    assert Settings(
        _env_file=None, **{**ok, "telegram_allowed_user_ids": "*"}
    ).telegram_enabled

    for key, bad in (
        ("telegram_webhook_secret", None),
        ("telegram_webhook_secret", "short"),
        ("telegram_webhook_secret", "has spaces and is long enough!!"),
        ("telegram_allowed_user_ids", ""),
        ("telegram_allowed_user_ids", "alice"),
    ):
        with pytest.raises(ValidationError) as exc:
            Settings(_env_file=None, **{**ok, key: bad})
        assert BOT_TOKEN not in str(exc.value)
        assert "short" not in str(exc.value).replace("TELEGRAM_WEBHOOK_SECRET", "")


def test_the_bot_is_off_without_a_token():
    assert not Settings(_env_file=None, **_prod_values()).telegram_enabled
    dev = Settings(
        _env_file=None,
        admin_email="a@example.com",
        groq_api_key="k",
        telegram_bot_token=BOT_TOKEN,
        telegram_webhook_secret=WEBHOOK_SECRET,
        telegram_allowed_user_ids="1",
    )
    assert not dev.telegram_enabled  # a token in dev is never used
