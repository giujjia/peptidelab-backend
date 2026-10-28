import json
import logging
import os

from fastapi import APIRouter, Depends, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import text
from app.core.database import get_db
from app.core.references import (
    PROJECT_ROOT, REFERENCE_DIR, REFERENCE_FILES, MANIFEST_FILE, reference_path,
    publicacao_em_andamento, referencias_inconsistentes,
)

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/health")
async def health_check(db: AsyncSession = Depends(get_db)):
    """Processo vivo e banco acessivel; detalhes do erro ficam so no log"""
    try:
        await db.execute(text("SELECT 1"))
        return {"status": "ok", "message": "API and Database are connected and healthy"}
    except Exception as e:
        logger.error(f"Health: banco indisponivel: {e}")
        return JSONResponse(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                            content={"status": "unavailable", "database": False})


def _schema_head() -> str:
    from alembic.script import ScriptDirectory
    from alembic.config import Config
    cfg = Config()
    cfg.set_main_option("script_location", os.path.join(PROJECT_ROOT, "alembic"))
    return ScriptDirectory.from_config(cfg).get_current_head()


@router.get("/health/ready")
async def readiness_check(db: AsyncSession = Depends(get_db)):
    """Pronto para processar: banco, schema na versao das migracoes e referencias publicadas

    Nao valida conteudo cientifico das referencias, so a presenca do conjunto publicado
    e a ausencia de troca em andamento ou de conjunto inconsistente
    """
    checks = {"database": False, "schema": False, "references": {}}
    try:
        await db.execute(text("SELECT 1"))
        checks["database"] = True
        versao = (await db.execute(text("SELECT version_num FROM alembic_version"))).scalar()
        checks["schema"] = versao == _schema_head()
    except Exception as e:
        logger.error(f"Readiness: banco ou schema indisponivel: {e}")

    for nome in REFERENCE_FILES:
        caminho = reference_path(nome)
        checks["references"][nome] = os.path.isfile(caminho) and os.path.getsize(caminho) > 0
    manifesto = os.path.join(REFERENCE_DIR, MANIFEST_FILE)
    try:
        with open(manifesto) as f:
            checks["references_release"] = json.load(f).get("release")
    except (OSError, ValueError):
        checks["references_release"] = None

    # Troca em andamento ou conjunto misto nao aceitam processamento
    checks["references_inconsistent"] = referencias_inconsistentes(REFERENCE_DIR)
    checks["references_publishing"] = publicacao_em_andamento(REFERENCE_DIR)
    pronto = (checks["database"] and checks["schema"] and all(checks["references"].values())
              and not checks["references_publishing"])
    return JSONResponse(status_code=200 if pronto else status.HTTP_503_SERVICE_UNAVAILABLE,
                        content={"status": "ready" if pronto else "not_ready", **checks})
