# Pydantic schema
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

# Single source of truth for the document lifecycle
DocumentStatus = Literal["uploaded", "processing", "ready", "failed"]


class QueryRequest(BaseModel):
    question: str = Field(
        ..., description="User's question", min_length=1, max_length=1000
    )


class SourceRef(BaseModel):
    doc_id: str
    file_name: str
    snippet: str


class QueryResponse(BaseModel):
    answer: str = Field(..., description="RAG response")
    sources: list[SourceRef] = Field(..., description="List of sources refered")
    sufficient_evidence: bool = Field(
        ..., description="Tells whether sufficient evidence is available for answer."
    )


# Used while uploading docuemnt
class DocumentInfo(BaseModel):
    """What the API returns for a document."""

    doc_id: str
    file_name: str
    status: DocumentStatus
    version: str


class StoredDocument(BaseModel):
    """Validates one entry when loading registry.json from disk."""

    doc_id: str
    file_name: str
    path: str
    version: str
    status: DocumentStatus
    uploaded_at: datetime
    processed_at: datetime | None = None
    error_message: str | None = None


# class AzureSearchRecord(BaseModel):
#     id: str = Field(..., alias="id", description="The strict string Key field for the index")
#     content: str = Field(..., description="The searchable text field (LangChain's text_key)")
#     content_vector: List[float] = Field(..., description="Collection(Edm.Single) array for vectors")

#     # Custom metadata fields (flat structure matching Azure index schema)
#     source: str
#     title: str
#     category: str
#     rating: Optional[float] = None

# Example mapping an external data packet
# record = AzureSearchRecord(
#     id="doc_001",
#     content="Azure AI Search allows native vectorization.",
#     content_vector=[0.012, -0.456, 0.789],
#     source="manual.txt",
#     title="AI Search Overview",
#     category="Cloud Systems"
# )
