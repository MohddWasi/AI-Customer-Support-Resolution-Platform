from app.core.openai_client import openai_client
from app.models.document_chunk import EMBEDDING_DIMENSIONS

MODEL_NAME = "text-embedding-3-small"


async def generate_embeddings(
        text: list[str]
) -> list[list[float]]:
    """
    Generate embeddings for a list of text chunks.
    """

    if not text:
        return []

    response = await openai_client.embeddings.create(
        model=MODEL_NAME,
        dimensions=EMBEDDING_DIMENSIONS,
        input=text
    )

    return [
        item.embedding
        for item in response.data
    ]
