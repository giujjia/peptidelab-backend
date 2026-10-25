from fastapi import FastAPI, Depends, HTTPException, status
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.api.routes import health, jobs, analysis, auth, processor
from app.core.database import engine, Base
from app.auth.security import get_current_user_id
from sqlalchemy import text
import asyncio
import contextlib
import logging

logger = logging.getLogger(__name__)

@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup: create tables with retry and advisory lock to prevent multi-worker race conditions
    logger.info("Attempting to connect to database to create tables...")
    max_retries = 15
    for attempt in range(1, max_retries + 1):
        try:
            async with engine.begin() as conn:
                if conn.dialect.name == "postgresql":
                    await conn.execute(text("SELECT pg_advisory_lock(718293)"))
                    try:
                        await conn.run_sync(Base.metadata.create_all)
                    finally:
                        await conn.execute(text("SELECT pg_advisory_unlock(718293)"))
                else:
                    await conn.run_sync(Base.metadata.create_all)
                logger.info("Tables verified/created successfully!")
                break
        except Exception as e:
            if attempt == max_retries:
                logger.error(f"Fatal error connecting to DB after {max_retries} attempts: {e}")
                raise
            logger.warning(f"Database not ready yet (attempt {attempt}/{max_retries}): {e}. Retrying in 2s...")
            await asyncio.sleep(2)
    yield
    # Shutdown
    await engine.dispose()

app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan,
    docs_url="/docs" if settings.ENABLE_DOCS else None,
    redoc_url=None,
    openapi_url="/openapi.json" if settings.ENABLE_DOCS else None
)

# Set up CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.FRONTEND_URL],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Include routers
app.include_router(health.router, tags=["health"])
app.include_router(auth.router, prefix=settings.API_V1_STR + "/auth", tags=["auth"])
app.include_router(jobs.router, prefix=settings.API_V1_STR + "/jobs", tags=["jobs"])
app.include_router(processor.router, prefix=settings.API_V1_STR + "/processor", tags=["processor"])
app.include_router(analysis.router, prefix=settings.API_V1_STR + "/analysis", tags=["analysis"])

@app.get(settings.API_V1_STR + "/protected", tags=["test"])
async def protected_route(user_id: str = Depends(get_current_user_id)):
    return {"message": "You are authenticated with PeptideLab!", "user_id": user_id}

