import uuid
from dataclasses import dataclass

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.document import Document, DocumentAccessLevel, DocumentSourceType
from app.models.document_chunk import DocumentChunk
from app.models.organization_member import OrganizationMember, OrganizationRole
from app.services.ingestion.embedder import generate_embeddings


@dataclass
class RetrievedChunk:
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
    # Cosine similarity: 1 = same direction, 0 = unrelated
    score: float


def allowed_access_levels(membership: OrganizationMember) -> list[DocumentAccessLevel]:
    """Customers only see public knowledge; support agents and admins also see internal knowledge."""
    if membership.role == OrganizationRole.CUSTOMER:
        return [DocumentAccessLevel.PUBLIC]
    return [DocumentAccessLevel.PUBLIC, DocumentAccessLevel.INTERNAL]


async def search_chunks(
    db: AsyncSession,
    membership: OrganizationMember,
    query: str,
    top_k: int = 5,
    source_types: list[DocumentSourceType] | None = None,
) -> list[RetrievedChunk]:
    """Vector search over the member's organization, limited to the access levels their role allows."""
    [query_embedding] = await generate_embeddings([query])

    distance = DocumentChunk.embedding.cosine_distance(query_embedding)
    statement = (
        select(DocumentChunk, Document.title, Document.url, distance.label("distance"))
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            DocumentChunk.organization_id == membership.organization_id,
            DocumentChunk.access_level.in_(allowed_access_levels(membership)),
        )
        .order_by(distance)
        .limit(top_k)
    )
    if source_types:
        statement = statement.where(DocumentChunk.source_type.in_(source_types))

    # Without this, the HNSW index filters after picking its nearest candidates,
    # so heavily filtered searches (e.g. customers) could return fewer than top_k rows.
    await db.execute(text("SET LOCAL hnsw.iterative_scan = strict_order"))
    rows = (await db.execute(statement)).all()

    return [
        RetrievedChunk(
            chunk_id=chunk.id,
            document_id=chunk.document_id,
            document_title=title,
            url=url,
            section=chunk.section,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            source_type=chunk.source_type,
            access_level=chunk.access_level,
            product=chunk.product,
            version=chunk.version,
            score=1 - row_distance,
        )
        for chunk, title, url, row_distance in rows
    ]


async def search_chunks_by_keyword(
    db: AsyncSession,
    membership: OrganizationMember,
    query: str,
    top_k: int = 5,
    source_types: list[DocumentSourceType] | None = None,
) -> list[RetrievedChunk]:
    """Keyword search over the member's organization and permitted access levels."""

    if not query.strip():
        return []

    search_query = func.websearch_to_tsquery("simple", query)

    rank = func.ts_rank_cd(
        DocumentChunk.search_vector,
        search_query,
    )

    statement = (
        select(
            DocumentChunk,
            Document.title,
            Document.url,
            rank.label("rank"),
        )
        .join(Document, Document.id == DocumentChunk.document_id)
        .where(
            DocumentChunk.organization_id == membership.organization_id,
            DocumentChunk.access_level.in_(allowed_access_levels(membership)),
            DocumentChunk.search_vector.op("@@")(search_query),
        )
        .order_by(rank.desc())
        .limit(top_k)
    )

    if source_types:
        statement = statement.where(
            DocumentChunk.source_type.in_(source_types)
        )

    rows = (await db.execute(statement)).all()

    return [
        RetrievedChunk(
            chunk_id=chunk.id,
            document_id=chunk.document_id,
            document_title=title,
            url=url,
            section=chunk.section,
            chunk_index=chunk.chunk_index,
            content=chunk.content,
            source_type=chunk.source_type,
            access_level=chunk.access_level,
            product=chunk.product,
            version=chunk.version,
            score=float(row_rank),
        )
        for chunk, title, url, row_rank in rows
    ]