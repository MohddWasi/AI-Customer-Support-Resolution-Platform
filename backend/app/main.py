from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.health import router as health_router
from app.core.config import settings

from contextlib import asynccontextmanager
from app.db.session import engine
from app.core.redis import redis_client
from app.core.openai_client import openai_client
from app.api.auth import router as auth_router
from app.api.organizations import router as organizations_router
from app.api.tickets import router as tickets_router
from app.api.retrieval import router as retrieval_router
from app.api.answers import router as answers_router
from app.api.knowledge import router as knowledge_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup code
    yield
    # Shutdown code
    await redis_client.aclose()
    await engine.dispose()
    await openai_client.close()

app = FastAPI(
    title="AI Customer Support Resolution Platform",
    version="0.1.0",
    lifespan=lifespan
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(health_router)
app.include_router(auth_router)
app.include_router(organizations_router)
app.include_router(tickets_router)
app.include_router(retrieval_router)
app.include_router(answers_router)
app.include_router(knowledge_router)
