import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, model_validator

from app.models.document import DocumentAccessLevel, DocumentSourceType


class KnowledgeSourceCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    url: HttpUrl | None = None


class KnowledgeSourceUpdateRequest(BaseModel):
    # Only the fields sent are changed; name can't be null
    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    url: HttpUrl | None = None


class KnowledgeSourceResponse(BaseModel):
    id: uuid.UUID
    name: str
    description: str | None
    url: str | None
    document_count: int
    created_at: datetime
    updated_at: datetime


class DocumentCreateRequest(BaseModel):
    """Either a web page (url) or a text/Markdown document (title + content)."""

    url: HttpUrl | None = None
    title: str | None = Field(default=None, min_length=1, max_length=500)
    content: str | None = Field(default=None, min_length=1, max_length=500_000)
    source_type: DocumentSourceType
    # Internal by default, so nothing becomes visible to customers by accident
    access_level: DocumentAccessLevel = DocumentAccessLevel.INTERNAL
    product: str | None = Field(default=None, max_length=100)
    version: str | None = Field(default=None, max_length=50)

    @model_validator(mode="after")
    def url_or_content(self) -> "DocumentCreateRequest":
        if self.url is not None and (self.title is not None or self.content is not None):
            raise ValueError("Send either url, or title and content, not both.")
        if self.url is None and (self.title is None or self.content is None):
            raise ValueError("Send url, or both title and content.")
        return self


class DocumentUpdateRequest(BaseModel):
    """Metadata only; it is copied to the document's chunks. title, source_type and access_level can't be null."""

    title: str | None = Field(default=None, min_length=1, max_length=500)
    source_type: DocumentSourceType | None = None
    access_level: DocumentAccessLevel | None = None
    product: str | None = Field(default=None, max_length=100)
    version: str | None = Field(default=None, max_length=50)


class DocumentResponse(BaseModel):
    id: uuid.UUID
    knowledge_source_id: uuid.UUID
    title: str
    url: str | None
    source_type: DocumentSourceType
    access_level: DocumentAccessLevel
    product: str | None
    version: str | None
    content_hash: str
    chunk_count: int
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)


class IngestionResponse(BaseModel):
    # skipped: the content hasn't changed since the last ingestion
    status: Literal["ingested", "skipped"]
    chunks: int
    document: DocumentResponse
