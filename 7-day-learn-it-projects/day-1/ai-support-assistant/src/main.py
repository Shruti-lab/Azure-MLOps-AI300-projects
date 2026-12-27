import logging
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Body,
    Depends,
    FastAPI,
    File,
    Header,
    HTTPException,
    Path,
    Request,
    UploadFile,
)
from fastapi.responses import JSONResponse

from src.chain import answer_question
from src.config import settings
from src.db.schema import DocumentInfo, EventGridEvent, QueryRequest, QueryResponse
from src.providers import get_vectorstore
from src.retriever import (
    DocumentRejected,
    accept_upload,
    get_registry,
    ingest_blob,
    ingest_documents,
)
from src.security import (
    authenticate,
    authenticate_upload,
    check_event_secret,
    check_telegram_secret,
)
from src.telegram import (
    handle_update,
    notify_document_result,
    parse_update,
    recent_updates,
)
from prometheus_fastapi_instrumentator import Instrumentator

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting in '%s' environment", settings.environment)
    if settings.is_production:
        if settings.telegram_enabled:
            # httpx logs every request URL at INFO, and a Telegram URL contains the
            # bot token. Keep those lines out of the logs.
            logging.getLogger("httpx").setLevel(logging.WARNING)
        # Users upload their own documents; docs_dir is not indexed. Fail fast if the
        # search index or the Cosmos DB container is missing or wrong.
        get_vectorstore()
        get_registry()
    else:
        results = ingest_documents()  # idempotent: unchanged files are skipped
        logger.info("Ingestion finished: %s", results)
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
# Must run before the app starts: middleware cannot be added inside lifespan.
Instrumentator().instrument(app).expose(app)
# Production: every route needs the access code and names its user (security.py).
# Dev: authenticate() lets everything through and returns no user.
router = APIRouter(prefix="/assistant/v1", dependencies=[Depends(authenticate)])


def _to_info(r) -> DocumentInfo:
    return DocumentInfo(
        doc_id=r.doc_id,
        file_name=r.file_name,
        status=r.status,
        version=r.version,
        format=r.format,
    )


@app.middleware("http")
async def limit_upload_size(request: Request, call_next):
    """Refuse oversized uploads from the Content-Length header, before the body is
    read (production only; the upload route does not exist in dev)."""
    if (
        settings.is_production
        and request.method == "POST"
        and request.url.path == "/assistant/v1/doc"
    ):
        length = request.headers.get("content-length", "")
        if not length.isdigit():
            return JSONResponse({"detail": "Length required"}, status_code=411)
        if int(length) > settings.max_upload_bytes + 64 * 1024:  # + form overhead
            return JSONResponse({"detail": "File too large"}, status_code=413)
    return await call_next(request)


MAX_AUDIO_BYTES = 25 * 1024 * 1024  # Groq's hard limit


@router.post("/transcribe")
def transcribe(  # sync def: FastAPI runs it in a threadpool (blocking Groq call)
    audio: UploadFile = File(...),
) -> dict[str, str]:
    """Transcribe spoken audio to text using Groq's Whisper API (free tier).

    Accepts webm, mp3, wav, m4a, ogg — any format Groq Whisper supports.
    Returns {"transcript": "<text>"}.

    The API key stays server-side; the UI sends only raw audio bytes.
    """
    _ALLOWED_TYPES = {
        "audio/wav",
        "audio/webm",
        "audio/mp4",
        "audio/mpeg",
        "audio/ogg",
        "audio/m4a",
        "audio/x-m4a",
    }
    if audio.content_type and audio.content_type not in _ALLOWED_TYPES:
        raise HTTPException(status_code=415, detail="Unsupported audio format")

    # Starlette spools large uploads to disk; check the known size before reading
    # the whole file into memory.
    if audio.size is not None and audio.size > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio too large (25 MB max)")
    data = audio.file.read(MAX_AUDIO_BYTES + 1)
    if len(data) > MAX_AUDIO_BYTES:
        raise HTTPException(status_code=413, detail="Audio too large (25 MB max)")

    try:
        from groq import Groq

        client = Groq(api_key=settings.groq_api_key.get_secret_value())
        result = client.audio.transcriptions.create(
            model=settings.groq_audio_model,  # fastest free-tier Whisper on Groq
            file=(audio.filename or "audio.webm", data),
            language="en",
        )
        return {"transcript": result.text.strip()}
    except Exception:
        logger.error("Transcription failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Transcription unavailable")


@router.post("/query", response_model=QueryResponse)
def query(
    req: QueryRequest,
    owner: Annotated[str | None, Depends(authenticate)],
) -> QueryResponse:  # sync def: FastAPI runs it in a threadpool
    try:
        return answer_question(req.question, owner)
    except Exception:
        logger.exception("Query failed")  # no question text in logs
        raise HTTPException(
            status_code=502, detail="The assistant is temporarily unavailable"
        )


@router.post("/doc", response_model=DocumentInfo, status_code=202)
def upload_doc(
    file: Annotated[UploadFile, File()],
    owner: Annotated[str, Depends(authenticate_upload)],  # production only
) -> DocumentInfo:
    """Store the file in the caller's own folder. Indexing runs afterwards, started by
    the blob-created event (POST /events/blob); poll GET /doc/{doc_id} for the status."""
    # Starlette spools large uploads to disk; read at most one byte over the limit.
    data = file.file.read(settings.max_upload_bytes + 1)
    try:
        return _to_info(accept_upload(owner, file.filename or "", data))
    except DocumentRejected as exc:  # message is written for the user
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception:
        logger.exception("Upload failed")  # no file name or content in logs
        raise HTTPException(status_code=502, detail="Could not store the document")


@router.get("/docs", response_model=list[DocumentInfo])
def list_docs(
    owner: Annotated[str | None, Depends(authenticate)],
) -> list[DocumentInfo]:
    return [_to_info(r) for r in get_registry().list_docs(owner)]


@router.get("/doc/{doc_id}", response_model=DocumentInfo)
def get_doc(
    doc_id: Annotated[str, Path(pattern=r"^[a-z0-9_-]{1,200}$")],
    owner: Annotated[str | None, Depends(authenticate)],
) -> DocumentInfo:
    rec = get_registry().get_doc(doc_id)
    # another user's document looks exactly like a missing one
    if rec is None or (owner is not None and rec.owner != owner):
        raise HTTPException(status_code=404, detail="Document not found")
    return _to_info(rec)


def _ingest_in_background(blob_path: str) -> None:
    try:
        result = ingest_blob(blob_path)
        logger.info("Blob event result: %s", result)
        notify_document_result(blob_path, result)  # Telegram users: ready / failed
    except Exception:
        logger.exception("Blob ingestion failed")  # never log the blob path or content


_BLOB_SUBJECT = "/blobServices/default/containers/{container}/blobs/"


@app.post("/events/blob")
def blob_events(
    events: list[EventGridEvent],
    background: BackgroundTasks,
    x_event_secret: Annotated[str | None, Header()] = None,
):
    """Event Grid webhook (production only): blob created -> index that document.

    Indexing runs in the background so Event Grid gets its 200 quickly; the result
    is recorded on the document (status ready / failed).
    """
    if not settings.is_production:
        raise HTTPException(status_code=404, detail="Not found")
    # Subscription handshake: echoing the one-time code proves we own the endpoint.
    for event in events:
        if event.event_type == "Microsoft.EventGrid.SubscriptionValidationEvent":
            return {"validationResponse": event.data.get("validationCode", "")}
    check_event_secret(x_event_secret)
    prefix = _BLOB_SUBJECT.format(container=settings.azure_storage_container)
    for event in events:
        if (
            event.event_type == "Microsoft.Storage.BlobCreated"
            and event.subject.startswith(prefix)
        ):
            background.add_task(_ingest_in_background, event.subject[len(prefix) :])
    return {"accepted": True}


@app.post("/telegram/webhook")
def telegram_webhook(
    payload: Annotated[dict[str, Any], Body()],
    background: BackgroundTasks,
    x_telegram_bot_api_secret_token: Annotated[str | None, Header()] = None,
):
    """Telegram webhook (production only, when TELEGRAM_BOT_TOKEN is set).

    Answers 200 straight away and handles the message in the background, so Telegram
    does not time out and resend it. Anything that is not a plain message is ignored
    with a 200 as well: a non-2xx answer would make Telegram retry it.
    """
    check_telegram_secret(x_telegram_bot_api_secret_token)
    update = parse_update(payload)
    if update is not None and not recent_updates.seen(update.update_id):
        background.add_task(handle_update, update)
    return {"ok": True}


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(router)
