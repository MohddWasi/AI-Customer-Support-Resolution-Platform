from openai import AsyncOpenAI

from app.core.config import settings

# One shared client (and connection pool) for embeddings and chat completions
openai_client = AsyncOpenAI(api_key=settings.OPENAI_API_KEY)
