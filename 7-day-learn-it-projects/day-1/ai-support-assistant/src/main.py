import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, FastAPI, File, HTTPException, Path, UploadFile

from src.chain import answer_question
from src.config import settings
from src.db.schema import DocumentInfo, QueryRequest, QueryResponse
from src.retriever import get_registry, ingest_documents
from prometheus_fastapi_instrumentator import Instrumentator

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Starting in '%s' environment", settings.environment)
    results = ingest_documents()  # idempotent: unchanged files are skipped
    logger.info("Ingestion finished: %s", results)
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)
# Must run before the app starts: middleware cannot be added inside lifespan.
Instrumentator().instrument(app).expose(app)
router = APIRouter(prefix="/assistant/v1")


def _to_info(r) -> DocumentInfo:
    return DocumentInfo(
        doc_id=r.doc_id, file_name=r.file_name, status=r.status, version=r.version
    )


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
) -> QueryResponse:  # sync def: FastAPI runs it in a threadpool
    try:
        return answer_question(req.question)
    except Exception:
        logger.exception("Query failed")  # no question text in logs
        raise HTTPException(
            status_code=502, detail="The assistant is temporarily unavailable"
        )


@router.get("/docs", response_model=list[DocumentInfo])
def list_docs() -> list[DocumentInfo]:
    return [_to_info(r) for r in get_registry().list_docs()]


@router.get("/doc/{doc_id}", response_model=DocumentInfo)
def get_doc(
    doc_id: Annotated[str, Path(pattern=r"^[a-z0-9-]{1,100}$")],
) -> DocumentInfo:
    rec = get_registry().get_doc(doc_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="Document not found")
    return _to_info(rec)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


app.include_router(router)
