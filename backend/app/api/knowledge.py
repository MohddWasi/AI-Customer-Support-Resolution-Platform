import enum
import logging
import uuid
from collections.abc import Awaitable
from typing import Any

import httpx
import openai
from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_roles
from app.core.config import settings
from app.db.session import get_db
from app.models.document import Document
from app.models.document_chunk import DocumentChunk
from app.models.knowledge_source import KnowledgeSource
from app.models.organization_member import OrganizationMember, OrganizationRole
from app.schemas.knowledge import (
    DocumentCreateRequest,
    DocumentResponse,
    DocumentUpdateRequest,
    IngestionResponse,
    KnowledgeSourceCreateRequest,
    KnowledgeSourceResponse,
    KnowledgeSourceUpdateRequest,
)
from app.services.audit import record_member_action
from app.services.ingestion.fetcher import FetchNotAllowedError
from app.services.ingestion.pipeline import ingest_cleaned_document, ingest_url

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/organizations/{organization_id}/knowledge-sources", tags=["Knowledge"])

# Managing knowledge changes what the AI answers and who can see it, so it's admin-only.
# Other members only read knowledge through retrieval.
require_admin = require_roles(OrganizationRole.ADMIN)

# Copied onto every chunk so retrieval can filter without a join
CHUNK_METADATA_FIELDS = ("source_type", "access_level", "product", "version")


def to_json(value: Any) -> Any:
    return value.value if isinstance(value, enum.Enum) else value


async def get_source_or_404(db: AsyncSession, membership: OrganizationMember, source_id: uuid.UUID) -> KnowledgeSource:
    source = await db.scalar(
        select(KnowledgeSource).where(
            KnowledgeSource.id == source_id,
            KnowledgeSource.organization_id == membership.organization_id,
        )
    )
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Knowledge source not found.")
    return source


async def get_document_or_404(db: AsyncSession, source: KnowledgeSource, document_id: uuid.UUID) -> Document:
    document = await db.scalar(
        select(Document).where(Document.id == document_id, Document.knowledge_source_id == source.id)
    )
    if document is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found.")
    return document


async def source_response(db: AsyncSession, source: KnowledgeSource) -> KnowledgeSourceResponse:
    document_count = await db.scalar(
        select(func.count(Document.id)).where(Document.knowledge_source_id == source.id)
    )
    return KnowledgeSourceResponse(
        id=source.id,
        name=source.name,
        description=source.description,
        url=source.url,
        document_count=document_count or 0,
        created_at=source.created_at,
        updated_at=source.updated_at,
    )


def to_document_response(document: Document, chunk_count: int) -> DocumentResponse:
    fields = {field: getattr(document, field) for field in DocumentResponse.model_fields if field != "chunk_count"}
    return DocumentResponse(**fields, chunk_count=chunk_count)


async def document_response(db: AsyncSession, document: Document) -> DocumentResponse:
    chunk_count = await db.scalar(
        select(func.count(DocumentChunk.id)).where(DocumentChunk.document_id == document.id)
    )
    return to_document_response(document, chunk_count or 0)


async def run_ingestion(db: AsyncSession, ingestion: Awaitable[dict]) -> dict:
    """Run an ingestion and turn its failures into HTTP errors (the transaction is rolled back)."""
    try:
        return await ingestion
    except FetchNotAllowedError as error:
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)) from error
    except httpx.HTTPError as error:
        await db.rollback()
        logger.warning("Fetching a page for ingestion failed: %r", error)
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail="The page could not be fetched.") from error
    except openai.OpenAIError as error:
        await db.rollback()
        logger.exception("Embedding during ingestion failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The embedding service is temporarily unavailable.",
        ) from error
    except ValueError as error:
        # Empty page, no extractable text, page too large
        await db.rollback()
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(error)) from error


@router.get("", response_model=list[KnowledgeSourceResponse])
async def list_knowledge_sources(
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[KnowledgeSourceResponse]:
    """List the organization's knowledge sources with their document counts."""
    rows = await db.execute(
        select(KnowledgeSource, func.count(Document.id))
        .outerjoin(Document, Document.knowledge_source_id == KnowledgeSource.id)
        .where(KnowledgeSource.organization_id == membership.organization_id)
        .group_by(KnowledgeSource.id)
        .order_by(KnowledgeSource.name)
    )
    return [
        KnowledgeSourceResponse(
            id=source.id,
            name=source.name,
            description=source.description,
            url=source.url,
            document_count=document_count,
            created_at=source.created_at,
            updated_at=source.updated_at,
        )
        for source, document_count in rows.all()
    ]


@router.post("", response_model=KnowledgeSourceResponse, status_code=status.HTTP_201_CREATED)
async def create_knowledge_source(
    data: KnowledgeSourceCreateRequest,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeSourceResponse:
    """Create a knowledge source (a named collection of documents)."""
    source = KnowledgeSource(
        organization_id=membership.organization_id,
        name=data.name,
        description=data.description,
        url=str(data.url) if data.url else None,
    )
    db.add(source)
    try:
        await db.flush()
    except IntegrityError as error:
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="A knowledge source with this name already exists.",
        ) from error

    record_member_action(db, membership, "knowledge_source.created", {"knowledge_source_id": str(source.id), "name": source.name})
    await db.commit()
    return await source_response(db, source)


@router.patch("/{source_id}", response_model=KnowledgeSourceResponse)
async def update_knowledge_source(
    source_id: uuid.UUID,
    data: KnowledgeSourceUpdateRequest,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> KnowledgeSourceResponse:
    """Rename a knowledge source or change its description or URL."""
    source = await get_source_or_404(db, membership, source_id)
    changes = data.model_dump(exclude_unset=True, mode="json")
    if "name" in changes and changes["name"] is None:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail="name can't be null.")

    diff = {}
    for field, value in changes.items():
        if getattr(source, field) != value:
            diff[field] = {"from": getattr(source, field), "to": value}
            setattr(source, field, value)

    if diff:
        try:
            await db.flush()
        except IntegrityError as error:
            await db.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="A knowledge source with this name already exists.",
            ) from error
        record_member_action(db, membership, "knowledge_source.updated", {"knowledge_source_id": str(source.id), "changes": diff})
        await db.commit()
        # updated_at is set by the database, so it has to be reloaded
        await db.refresh(source)

    return await source_response(db, source)


@router.delete("/{source_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_knowledge_source(
    source_id: uuid.UUID,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a knowledge source with all its documents and chunks; they stop appearing in answers immediately."""
    source = await get_source_or_404(db, membership, source_id)
    document_count = await db.scalar(select(func.count(Document.id)).where(Document.knowledge_source_id == source.id))

    record_member_action(
        db,
        membership,
        "knowledge_source.deleted",
        {"knowledge_source_id": str(source.id), "name": source.name, "documents_deleted": document_count},
    )
    # Documents and chunks are removed by ON DELETE CASCADE
    await db.delete(source)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{source_id}/documents", response_model=list[DocumentResponse])
async def list_documents(
    source_id: uuid.UUID,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> list[DocumentResponse]:
    """List a knowledge source's documents with their chunk counts."""
    source = await get_source_or_404(db, membership, source_id)
    rows = await db.execute(
        select(Document, func.count(DocumentChunk.id))
        .outerjoin(DocumentChunk, DocumentChunk.document_id == Document.id)
        .where(Document.knowledge_source_id == source.id)
        .group_by(Document.id)
        .order_by(Document.title)
    )
    return [to_document_response(document, chunk_count) for document, chunk_count in rows.all()]


@router.post("/{source_id}/documents", response_model=IngestionResponse, status_code=status.HTTP_201_CREATED)
async def create_document(
    source_id: uuid.UUID,
    data: DocumentCreateRequest,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> IngestionResponse:
    """Add a document from a web page (url) or from text, then chunk, embed and store it.

    Web pages must be https on an allowed host (INGESTION_ALLOWED_HOSTS).
    """
    source = await get_source_or_404(db, membership, source_id)
    url = str(data.url) if data.url else None

    duplicate = select(Document.id).where(Document.knowledge_source_id == source.id)
    duplicate = duplicate.where(Document.url == url) if url else duplicate.where(Document.title == data.title)
    if await db.scalar(duplicate) is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This document already exists in the knowledge source. Update or re-ingest it instead.",
        )

    common = {
        "session": db,
        "organization_id": membership.organization_id,
        "knowledge_source_id": source.id,
        "source_type": data.source_type,
        "access_level": data.access_level,
        "product": data.product,
        "version": data.version,
    }
    if url:
        result = await run_ingestion(db, ingest_url(**common, url=url, allowed_hosts=settings.INGESTION_ALLOWED_HOSTS))
    else:
        result = await run_ingestion(db, ingest_cleaned_document(**common, title=data.title, content=data.content))

    document = await db.get(Document, uuid.UUID(result["document_id"]))
    record_member_action(
        db,
        membership,
        "document.ingested",
        {
            "knowledge_source_id": str(source.id),
            "document_id": str(document.id),
            "title": document.title,
            "url": document.url,
            "access_level": document.access_level.value,
            "chunks": result["chunks"],
        },
    )
    await db.commit()
    return IngestionResponse(status=result["status"], chunks=result["chunks"], document=await document_response(db, document))


@router.patch("/{source_id}/documents/{document_id}", response_model=DocumentResponse)
async def update_document(
    source_id: uuid.UUID,
    document_id: uuid.UUID,
    data: DocumentUpdateRequest,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> DocumentResponse:
    """Change a document's metadata. Access level and the other filter fields are applied to its chunks too."""
    source = await get_source_or_404(db, membership, source_id)
    document = await get_document_or_404(db, source, document_id)

    changes = data.model_dump(exclude_unset=True)
    for required in ("title", "source_type", "access_level"):
        if required in changes and changes[required] is None:
            raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"{required} can't be null.")

    diff = {}
    for field, value in changes.items():
        if getattr(document, field) != value:
            diff[field] = {"from": to_json(getattr(document, field)), "to": to_json(value)}
            setattr(document, field, value)

    if diff:
        chunk_changes = {field: changes[field] for field in CHUNK_METADATA_FIELDS if field in diff}
        if chunk_changes:
            await db.execute(
                update(DocumentChunk)
                .where(DocumentChunk.document_id == document.id)
                .values(**chunk_changes, updated_at=func.now())
            )
        record_member_action(db, membership, "document.updated", {"document_id": str(document.id), "changes": diff})
        await db.commit()
        await db.refresh(document)

    return await document_response(db, document)


@router.delete("/{source_id}/documents/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_document(
    source_id: uuid.UUID,
    document_id: uuid.UUID,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Delete a document and its chunks. Past citations keep their snapshot of the source."""
    source = await get_source_or_404(db, membership, source_id)
    document = await get_document_or_404(db, source, document_id)

    record_member_action(
        db,
        membership,
        "document.deleted",
        {"knowledge_source_id": str(source.id), "document_id": str(document.id), "title": document.title, "url": document.url},
    )
    await db.delete(document)
    await db.commit()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/{source_id}/documents/{document_id}/reingest", response_model=IngestionResponse)
async def reingest_document(
    source_id: uuid.UUID,
    document_id: uuid.UUID,
    membership: OrganizationMember = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
) -> IngestionResponse:
    """Fetch a web-page document again; its chunks are replaced only if the content changed."""
    source = await get_source_or_404(db, membership, source_id)
    document = await get_document_or_404(db, source, document_id)
    if document.url is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Only documents added from a URL can be re-ingested. Delete and re-add text documents.",
        )

    result = await run_ingestion(
        db,
        ingest_url(
            session=db,
            organization_id=membership.organization_id,
            knowledge_source_id=source.id,
            url=document.url,
            source_type=document.source_type,
            access_level=document.access_level,
            product=document.product,
            version=document.version,
            allowed_hosts=settings.INGESTION_ALLOWED_HOSTS,
        ),
    )

    record_member_action(
        db,
        membership,
        "document.reingested",
        {"document_id": str(document.id), "status": result["status"], "chunks": result["chunks"]},
    )
    await db.commit()
    await db.refresh(document)
    return IngestionResponse(status=result["status"], chunks=result["chunks"], document=await document_response(db, document))
