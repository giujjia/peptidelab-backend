import uuid
import json
import logging
import sqlite3
import os
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_status import atualizar_task
from app.services.task_attempt import TentativaObsoleta
from app.services.analysis_session import obter_sessao
from app.core.references import leitura_de_referencias, publicacao_em_andamento

logger = logging.getLogger(__name__)


def _atualizar(task_id: str, **kwargs) -> bool:
    """Atualiza a task com a sessao deste modulo; False quando a tentativa perdeu a posse"""
    return atualizar_task(task_id, session_factory=SyncSessionLocal, **kwargs)


def _uniprot_for(cursor, origin_id: str) -> list:
    if not origin_id:
        return []
    cursor.execute("SELECT uniprot_id FROM id_mapping WHERE target_id = ?", (origin_id,))
    result = [r[0] for r in cursor.fetchall()]
    if not result:
        base = origin_id.split(".")[0]
        if not base:
            return []
        cursor.execute(
            "SELECT uniprot_id FROM id_mapping WHERE target_id = ? OR (target_id >= ? AND target_id < ?) ORDER BY target_id",
            (base, base + ".", base + "/"),
        )
        result = [r[0] for r in cursor.fetchall()]
    return result

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

DB_PATH = os.path.join(STORAGE_DIR, "data", "id_mappings.db")

async def criar_task(
    db: AsyncSession,
    session_id: str,
    sheet_name: str,
    col_origin: str,
    total_rows: int,
    user_id: Optional[str] = None,
) -> str:
    """Registra uma nova task de ID Mapping no banco de dados com status pending"""
    task_id = str(uuid.uuid4())
    payload = {
        "sheet_name": sheet_name,
        "col_origin": col_origin
    }
    task = AsyncTask(
        id=task_id,
        user_id=user_id,
        task_type="id_mapping",
        session_id=session_id,
        status="pending",
        total=total_rows,
        payload=json.dumps(payload),
        max_attempts=3
    )
    db.add(task)
    await db.commit()
    return task_id

async def obter_status(db: AsyncSession, task_id: str, user_id: Optional[str] = None) -> Optional[dict]:
    """Recupera o status de uma task diretamente do banco de dados com validação de ownership"""
    task = await db.get(AsyncTask, task_id)
    if not task:
        return None
    if task.user_id and task.user_id != user_id:
        return None
    return {
        "status": task.status,
        "progress": task.progress,
        "total": task.total,
        "error": task.error
    }

def run_id_mapping(
    task_id: str,
    session_id: str,
    sheet_name: str,
    col_origin: str,
    user_id: Optional[str] = None,
):
    """Busca os IDs UniProt correspondentes no SQLite local"""
    session = obter_sessao(session_id, user_id=user_id)
    if not session:
        _atualizar(task_id, status="error", error="Session expired or not found")
        return

    df = session.sheets.get(sheet_name)
    if df is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_name}' not found")
        return

    if publicacao_em_andamento(os.path.dirname(DB_PATH)):
        _atualizar(task_id, status="error", error="ID mapping database is being updated. Try again later.")
        return

    if not os.path.exists(DB_PATH):
        logger.error(f"ID mapping database unavailable at {DB_PATH}")
        _atualizar(task_id, status="error", error="ID mapping database unavailable")
        return

    uniprot_ids = []
    cache = {}
    total = len(df)

    with leitura_de_referencias(os.path.dirname(DB_PATH)):
        try:
            conn = sqlite3.connect(DB_PATH)
            cursor = conn.cursor()
        except Exception as e:
            logger.error(f"Error connecting to ID mapping database: {e}", exc_info=True)
            _atualizar(task_id, status="error", error="Error connecting to ID mapping database")
            return

        try:
            if not _atualizar(task_id, status="running"):
                logger.info(f"ID Mapping task {task_id} cancelada antes de iniciar")
                return
            for i, value in enumerate(df[col_origin]):
                # Cancelamento conferido junto com o progresso, a cada 1000 linhas
                if i % 1000 == 0 and i and not _atualizar(task_id, progress=i):
                    logger.info(f"ID Mapping task {task_id} interrompida por cancelamento na linha {i}")
                    return

                key = str(value).strip()
                mapped = cache.get(key)
                if mapped is None:
                    distintos = list(dict.fromkeys(u for u in _uniprot_for(cursor, key) if u))
                    mapped = "|".join(distintos) if distintos else "Not Found"
                    cache[key] = mapped
                uniprot_ids.append(mapped)

            df = df.copy()
            df["UniProt_ID"] = uniprot_ids
            session.sheets[sheet_name] = df

            _atualizar(task_id, status="done", progress=total)
            logger.info(f"ID Mapping task {task_id} concluida — {total} linhas processadas")
        except TentativaObsoleta as e:
            logger.info(f"ID Mapping task {task_id}: resultado descartado, {e}")
        except Exception as e:
            logger.error(f"Erro no mapeamento: {e}", exc_info=True)
            _atualizar(task_id, status="error", error="Error during ID mapping")
        finally:
            conn.close()
