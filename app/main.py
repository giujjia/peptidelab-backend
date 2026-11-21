from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.api.routes import health, jobs, analysis, auth, processor
from app.core.database import engine, Base
# Todos os modelos registrados antes do create_all
from app import models as _models  # noqa: F401
from sqlalchemy import text
import asyncio
import contextlib
import logging
import os

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BOOTSTRAP_LOCK_ID = 718293


def _alembic_upgrade_head() -> None:
    """Aplica as migracoes pendentes; Config sem ini para nao reconfigurar o logging da aplicacao"""
    from alembic import command
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", os.path.join(PROJECT_ROOT, "alembic"))
    command.upgrade(cfg, "head")


async def bootstrap_database() -> None:
    """Banco vazio recebe as tabelas pelo create_all; evolucao de schema vem das migracoes

    No PostgreSQL a trava consultiva fica em conexao propria e so e solta depois do
    commit do create_all e do fim das migracoes, entao varios workers sobem sem corrida
    """
    async with engine.connect() as lock_conn:
        postgres = lock_conn.dialect.name == "postgresql"
        if postgres:
            await lock_conn.execute(text("SELECT pg_advisory_lock(:id)"), {"id": BOOTSTRAP_LOCK_ID})
            await lock_conn.commit()
        try:
            async with engine.begin() as conn:
                await conn.run_sync(Base.metadata.create_all)
            if settings.RUN_MIGRATIONS_ON_STARTUP:
                await asyncio.to_thread(_alembic_upgrade_head)
        finally:
            if postgres:
                await lock_conn.execute(text("SELECT pg_advisory_unlock(:id)"), {"id": BOOTSTRAP_LOCK_ID})
                await lock_conn.commit()


@contextlib.asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup com novas tentativas enquanto o banco sobe
    logger.info("Attempting to connect to database to create tables...")
    max_retries = 15
    for attempt in range(1, max_retries + 1):
        try:
            await bootstrap_database()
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
cors_origins = [settings.FRONTEND_URL]
if settings.ENVIRONMENT.lower() != "production":
    if "localhost" in settings.FRONTEND_URL:
        cors_origins.append(settings.FRONTEND_URL.replace("localhost", "127.0.0.1", 1))
    elif "127.0.0.1" in settings.FRONTEND_URL:
        cors_origins.append(settings.FRONTEND_URL.replace("127.0.0.1", "localhost", 1))

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type"],
)

# Include routers
app.include_router(health.router, tags=["health"])
app.include_router(auth.router, prefix=settings.API_V1_STR + "/auth", tags=["auth"])
app.include_router(jobs.router, prefix=settings.API_V1_STR + "/jobs", tags=["jobs"])
app.include_router(processor.router, prefix=settings.API_V1_STR + "/processor", tags=["processor"])
app.include_router(analysis.router, prefix=settings.API_V1_STR + "/analysis", tags=["analysis"])

