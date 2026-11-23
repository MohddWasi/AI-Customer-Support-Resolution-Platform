import uuid

from pydantic import BaseModel, ConfigDict, Field

from app.models.document import DocumentAccessLevel, DocumentSourceType


class RetrievalSearchRequest(BaseModel):
    query: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)
    # Optional filter, e.g. only troubleshooting documents
    source_types: list[DocumentSourceType] | None = None


class RetrievedChunkResponse(BaseModel):
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    url: str | None
    section: str | None
    chunk_index: int
    content: str
    source_type: DocumentSourceType
    access_level: DocumentAccessLevel
    product: str | None
    version: str | None
    score: float

    model_config = ConfigDict(from_attributes=True)


class RetrievalSearchResponse(BaseModel):
    query: str
    results: list[RetrievedChunkResponse]


class AnswerRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int = Field(default=5, ge=1, le=20)


class CitationResponse(BaseModel):
    # The [n] used in the answer text
    number: int
    chunk_id: uuid.UUID
    document_id: uuid.UUID
    document_title: str
    url: str | None
    source_type: DocumentSourceType
    # The cited chunk's text, so the UI can show the evidence
    text: str


class AnswerResponse(BaseModel):
    question: str
    answer: str
    citations: list[CitationResponse]
    # Every chunk given to the model, cited or not
    sources: list[RetrievedChunkResponse]
    model: str | None
    prompt_version: str
    prompt_tokens: int
    completion_tokens: int
    retrieval_ms: float
    generation_ms: float
