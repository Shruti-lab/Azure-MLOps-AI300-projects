import logging
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, FastAPI, HTTPException, Path

from src.chain import answer_question
from src.config import settings
from src.db.schema import DocumentInfo, QueryRequest, QueryResponse
from src.retriever import get_registry, ingest_documents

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
router = APIRouter(prefix="/assistant/v1")


def _to_info(r) -> DocumentInfo:
    return DocumentInfo(
        doc_id=r.doc_id, file_name=r.file_name, status=r.status, version=r.version
    )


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
