import logging

import openai
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_organization_member
from app.db.session import get_db
from app.models.organization_member import OrganizationMember
from app.schemas.retrieval import RetrievalSearchRequest, RetrievalSearchResponse
from app.services.retrieval import search_chunks

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/organizations/{organization_id}/retrieval", tags=["Retrieval"])


@router.post("/search", response_model=RetrievalSearchResponse)
async def search_knowledge(
    data: RetrievalSearchRequest,
    membership: OrganizationMember = Depends(get_organization_member),
    db: AsyncSession = Depends(get_db),
) -> RetrievalSearchResponse:
    """Return the knowledge chunks most similar to the query that the member is allowed to see."""
    try:
        results = await search_chunks(
            db,
            membership,
            data.query,
            top_k=data.top_k,
            source_types=data.source_types,
        )
    except openai.OpenAIError:
        logger.exception("Embedding request failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The search service is temporarily unavailable.",
        )

    return RetrievalSearchResponse(query=data.query, results=results)
