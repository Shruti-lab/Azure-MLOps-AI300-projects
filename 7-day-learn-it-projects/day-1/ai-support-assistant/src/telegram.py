"""Telegram bot adapter. Production only, webhook only (no polling).

    user -> Telegram -> POST /telegram/webhook -> handle_update() -> reply

The bot is just another client of the same core code the HTTP API uses: it calls
accept_upload / answer_question / get_registry directly, with the owner "tg-<id>",
so it gets the same validation, rate limits and per-user isolation.

Indexing is event driven: a document goes to Blob Storage here, Event Grid then calls
POST /events/blob, and notify_document_result() messages the user when the document
is ready or failed.

The bot token is part of every Telegram URL, and httpx puts URLs in its log lines and
in exception messages. So this module never logs an httpx exception or URL: it logs
only the exception type and the HTTP status.
"""

import logging
import re
import threading
from collections import OrderedDict
from typing import Any

import httpx
from fastapi import HTTPException
from pydantic import BaseModel, Field

from src.chain import answer_question
from src.config import settings
from src.db.schema import QueryResponse
from src.retriever import DocumentRejected, accept_upload, get_registry
from src.security import limiter

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org"
_TIMEOUT = httpx.Timeout(15.0)
_MAX_TEXT = 4000  # Telegram's limit is 4096 characters per message
_MAX_QUESTION = 1000  # same as QueryRequest

HELP = (
    "Send me a PDF, .md or .txt file and I will read it. "
    "When it is ready, ask me questions about it.\n\n"
    "Your documents are private: only you can see them.\n\n"
    "/docs - list your documents\n"
    "/help - show this message"
)


# ---------------------------------------------------------------- Telegram payloads
# Data from outside the application: Pydantic. Unknown fields are ignored.
class TelegramUser(BaseModel):
    id: int
    is_bot: bool = False


class TelegramChat(BaseModel):
    id: int
    type: str


class TelegramDocument(BaseModel):
    file_id: str
    file_name: str | None = None
    file_size: int | None = None


class TelegramMessage(BaseModel):
    message_id: int
    from_user: TelegramUser | None = Field(default=None, alias="from")
    chat: TelegramChat
    text: str | None = None
    document: TelegramDocument | None = None


class TelegramUpdate(BaseModel):
    update_id: int
    message: TelegramMessage | None = None


# ---------------------------------------------------------------- repeated updates
class _RecentUpdates:
    """Telegram resends an update when it does not get a 200 in time. Remember the
    last few ids so one message is not handled twice (per process)."""

    def __init__(self, size: int = 1000) -> None:
        self._ids: OrderedDict[int, None] = OrderedDict()
        self._size = size
        self._lock = threading.Lock()

    def seen(self, update_id: int) -> bool:
        with self._lock:
            if update_id in self._ids:
                return True
            self._ids[update_id] = None
            if len(self._ids) > self._size:
                self._ids.popitem(last=False)
            return False

    def clear(self) -> None:
        with self._lock:
            self._ids.clear()


recent_updates = _RecentUpdates()


# ---------------------------------------------------------------- Telegram API
class TelegramError(Exception):
    """A Telegram call failed. The message never contains a URL or the bot token."""


def _log_failure(action: str, exc: Exception) -> None:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    logger.warning(
        "Telegram %s failed: %s (status %s)", action, type(exc).__name__, status
    )


def _token() -> str:
    assert settings.telegram_bot_token is not None  # webhook only runs when enabled
    return settings.telegram_bot_token.get_secret_value()


def send_message(chat_id: int, text: str) -> None:
    """Send plain text (no markup, so a document's text cannot inject formatting)."""
    try:
        response = httpx.post(
            f"{_API}/bot{_token()}/sendMessage",
            json={
                "chat_id": chat_id,
                "text": text[:_MAX_TEXT],
                "disable_web_page_preview": True,
            },
            timeout=_TIMEOUT,
        )
        response.raise_for_status()
    except httpx.HTTPError as exc:
        _log_failure("sendMessage", exc)  # never the exception itself: it holds the URL


def download_file(file_id: str, max_bytes: int) -> bytes:
    """Download a file the user sent. Stops reading once it is bigger than max_bytes."""
    try:
        info = httpx.post(
            f"{_API}/bot{_token()}/getFile", json={"file_id": file_id}, timeout=_TIMEOUT
        )
        info.raise_for_status()
        file_path = info.json()["result"]["file_path"]
        if not isinstance(file_path, str) or not re.fullmatch(
            r"[A-Za-z0-9_./-]+", file_path
        ):
            raise TelegramError("unexpected file path")
        if ".." in file_path:
            raise TelegramError("unexpected file path")
        parts: list[bytes] = []
        size = 0
        with httpx.stream(
            "GET", f"{_API}/file/bot{_token()}/{file_path}", timeout=_TIMEOUT
        ) as response:
            response.raise_for_status()
            for part in response.iter_bytes():
                size += len(part)
                if size > max_bytes:
                    raise DocumentRejected("The file is too large")
                parts.append(part)
        return b"".join(parts)
    except DocumentRejected:
        raise
    except TelegramError:
        raise
    except (httpx.HTTPError, KeyError, ValueError, TypeError) as exc:
        _log_failure("download", exc)
        raise TelegramError(
            "download failed"
        ) from None  # drop the chain: it has the URL


# ---------------------------------------------------------------- handling messages
def is_allowed(telegram_user_id: int) -> bool:
    ids = settings.telegram_allowed_ids
    return "*" in ids or str(telegram_user_id) in ids


def _format_answer(result: QueryResponse) -> str:
    if not result.sufficient_evidence or not result.sources:
        return result.answer
    lines = [
        f"- {s.file_name}" + (f" (page {s.page})" if s.page else "")
        for s in result.sources
    ]
    return result.answer + "\n\nSources:\n" + "\n".join(lines)


def _list_documents(owner: str) -> str:
    docs = get_registry().list_docs(owner)
    if not docs:
        return (
            "You have not uploaded any documents yet. Send me a PDF, .md or .txt file."
        )
    lines = []
    for d in docs:
        line = f"- {d.file_name}: {d.status}"
        if d.status == "failed" and d.error_message:
            line += f" ({d.error_message})"
        lines.append(line)
    return "Your documents:\n" + "\n".join(lines)


def handle_update(update: TelegramUpdate) -> None:
    """Handle one message. Runs in the background, after Telegram got its 200."""
    msg = update.message
    # private chats only: in a group the chat is shared, so it is not one user's library
    if msg is None or msg.from_user is None or msg.from_user.is_bot:
        return
    if msg.chat.type != "private":
        return

    chat_id = msg.chat.id
    owner = f"tg-{msg.from_user.id}"

    try:
        if not is_allowed(msg.from_user.id):
            send_message(chat_id, "Sorry, this assistant is private.")
            return
        try:
            limiter.check(f"{owner}:any", settings.rate_limit_per_minute, 60)
        except HTTPException:
            send_message(
                chat_id, "You are sending messages too fast. Please wait a minute."
            )
            return

        if msg.document is not None:
            _handle_document(owner, chat_id, msg.document)
            return

        text = (msg.text or "").strip()
        if not text or text.startswith("/"):
            command = text.split()[0].split("@")[0] if text else ""
            send_message(
                chat_id, _list_documents(owner) if command == "/docs" else HELP
            )
            return
        if len(text) > _MAX_QUESTION:
            send_message(
                chat_id, f"Please keep your question under {_MAX_QUESTION} characters."
            )
            return
        send_message(chat_id, _format_answer(answer_question(text, owner)))
    except Exception:
        logger.exception("Telegram update failed")  # no message text in the log
        send_message(chat_id, "Something went wrong. Please try again in a moment.")


def _handle_document(owner: str, chat_id: int, doc: TelegramDocument) -> None:
    limit = settings.max_upload_bytes
    if doc.file_size is not None and doc.file_size > limit:
        send_message(
            chat_id, f"That file is too large (max {limit // (1024 * 1024)} MB)."
        )
        return
    try:
        limiter.check(f"{owner}:upload", settings.upload_limit_per_hour, 3600)
    except HTTPException:
        send_message(
            chat_id, "You have uploaded too many files. Please try again later."
        )
        return
    try:
        data = download_file(doc.file_id, limit)
        record = accept_upload(owner, doc.file_name or "", data)
    except DocumentRejected as exc:  # the message is written for the user
        send_message(chat_id, f"I could not use that file: {exc}.")
        return
    except TelegramError:
        send_message(
            chat_id, "I could not download that file from Telegram. Please try again."
        )
        return
    except Exception:
        logger.exception("Telegram upload failed")
        send_message(chat_id, "I could not store that file. Please try again later.")
        return

    if record.status == "ready":  # the same file again: no new event will come
        send_message(chat_id, f"{record.file_name} is already uploaded and ready.")
    else:
        send_message(
            chat_id,
            f"Got {record.file_name}. I am reading it now and will message you when it is ready.",
        )


def notify_document_result(blob_path: str, result: str) -> None:
    """After indexing: tell the user their document is ready or failed.

    Called from the blob-created event handler. Never raises: a failed notification
    must not turn a successful indexing into an error.
    """
    if not settings.telegram_enabled or result not in ("ready", "failed"):
        return
    try:
        owner, doc_id, _ = blob_path.split("/")
        match = re.fullmatch(r"tg-(\d{1,20})", owner)
        record = get_registry().get_doc(doc_id)
        if match is None or record is None or record.owner != owner:
            return
        # a private chat has the same id as the user
        chat_id = int(match.group(1))
        if result == "ready":
            text = f"{record.file_name} is ready. Ask me anything about it."
        else:
            reason = record.error_message or "Document processing failed"
            text = f"I could not process {record.file_name}: {reason}."
        send_message(chat_id, text)
    except Exception:
        logger.exception("Could not send the document notification")


def parse_update(payload: dict[str, Any]) -> TelegramUpdate | None:
    """Validate a webhook body. None = not something we handle (still answer 200)."""
    try:
        return TelegramUpdate.model_validate(payload)
    except ValueError:
        logger.warning("Ignoring a malformed Telegram update")
        return None
