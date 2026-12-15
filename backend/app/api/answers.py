import logging

import openai
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_organization_member
from app.db.session import get_db
from app.models.organization_member import OrganizationMember
from app.schemas.retrieval import AnswerRequest, AnswerResponse, CitationResponse
from app.services.answering import answer_question

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/organizations/{organization_id}/rag", tags=["RAG"])


@router.post("/answer", response_model=AnswerResponse)
async def answer(
    data: AnswerRequest,
    membership: OrganizationMember = Depends(get_organization_member),
    db: AsyncSession = Depends(get_db),
) -> AnswerResponse:
    """Answer a question from the knowledge the member may see, citing the sources used."""
    try:
        result = await answer_question(db, membership, data.question, top_k=data.top_k)
    except openai.OpenAIError:
        logger.exception("Answer generation failed")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="The answer service is temporarily unavailable.",
        )

    return AnswerResponse(
        question=data.question,
        answer=result.answer,
        citations=[
            CitationResponse(
                number=citation.number,
                chunk_id=citation.chunk.chunk_id,
                document_id=citation.chunk.document_id,
                document_title=citation.chunk.document_title,
                url=citation.chunk.url,
                source_type=citation.chunk.source_type,
                text=citation.chunk.content,
            )
            for citation in result.citations
        ],
        sources=result.sources,
        model=result.model,
        prompt_version=result.prompt_version,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        retrieval_ms=result.retrieval_ms,
        generation_ms=result.generation_ms,
    )
