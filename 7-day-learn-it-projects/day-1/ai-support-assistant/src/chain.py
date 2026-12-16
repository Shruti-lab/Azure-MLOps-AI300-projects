from functools import lru_cache
from pathlib import Path

from langchain_core.output_parsers import StrOutputParser
from langchain_core.prompts import ChatPromptTemplate

from src.config import settings
from src.db.schema import QueryResponse, SourceRef
from src.providers import get_chat_model
from src.retriever import retrieve
from src.metrics import REFUSAL_COUNTER, QUERY_COUNTER, RETRIEVAL_SCORE, CHUNKS_RETRIEVED

REFUSAL = "I don't know based on the available documents."


@lru_cache
def _chain():
    text = (Path(settings.prompts_dir) / "system_prompt-v1.txt").read_text(
        encoding="utf-8"
    )
    return ChatPromptTemplate.from_template(text) | get_chat_model() | StrOutputParser()


def answer_question(question: str) -> QueryResponse:
    QUERY_COUNTER.inc()  # every query, answered or refused
    chunks = retrieve(question)
    CHUNKS_RETRIEVED.observe(len(chunks))
    if not chunks:  # no evidence: don't even call the LLM
        REFUSAL_COUNTER.inc()
        return QueryResponse(answer=REFUSAL, sources=[], sufficient_evidence=False)

    context = "\n\n".join(f"[{c.file_name}]\n{c.content}" for c in chunks)
    answer = _chain().invoke({"context": context, "question": question})

    seen: set[str] = set()
    sources: list[SourceRef] = []
    for c in chunks:
        RETRIEVAL_SCORE.observe(c.score)
        if c.doc_id not in seen:
            seen.add(c.doc_id)
            sources.append(
                SourceRef(
                    doc_id=c.doc_id, file_name=c.file_name, snippet=c.content
                )
            )
    return QueryResponse(answer=answer, sources=sources, sufficient_evidence=True)
