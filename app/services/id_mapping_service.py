import uuid
import json
import logging
import sqlite3
import os
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_attempt import e_dona
from app.services.analysis_session import obter_sessao

logger = logging.getLogger(__name__)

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

def _atualizar(task_id: str, **kwargs):
    """Atualiza campos específicos da task salvando de volta no banco de dados (síncrono para worker)"""
    with SyncSessionLocal() as db:
        task = db.get(AsyncTask, task_id)
        if task and not e_dona(task):
            # Tentativa que perdeu a posse nao altera o estado da task
            logger.warning(f"Task {task_id}: gravacao de tentativa obsoleta descartada {list(kwargs)}")
            return
        if task:
            for key, val in kwargs.items():
                if hasattr(task, key):
                    setattr(task, key, val)
            db.commit()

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
        _atualizar(task_id, status="error", error="Sessao expirada ou nao encontrada")
        return

    df = session.sheets.get(sheet_name)
    if df is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_name}' nao encontrada")
        return

    if not os.path.exists(DB_PATH):
        _atualizar(task_id, status="error", error=f"Banco de IDs nao disponivel em {DB_PATH}")
        return

    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
    except Exception as e:
        _atualizar(task_id, status="error", error=f"Erro ao conectar ao banco de IDs: {e}")
        return

    _atualizar(task_id, status="running")

    uniprot_ids = []
    total = len(df)
    
    try:
        for i, row in df.iterrows():
            origin_id = str(row[col_origin]).strip()
            
            # Busca exata (target_id = origin_id)
            cursor.execute("SELECT uniprot_id FROM id_mapping WHERE target_id = ?", (origin_id,))
            result = [r[0] for r in cursor.fetchall()]

            # Tentar base id sem versão (e.g. NP_123456.1 -> NP_123456) caso não ache com a versão
            if not result and "." in origin_id:
                base_id = origin_id.split(".")[0]
                cursor.execute("SELECT uniprot_id FROM id_mapping WHERE target_id = ?", (base_id,))
                result = [r[0] for r in cursor.fetchall()]

            # Todos os UniProt distintos do accession, na ordem de aparicao
            distintos = list(dict.fromkeys(u for u in result if u))
            uniprot_ids.append("|".join(distintos) if distintos else "Not Found")

            # Atualiza o progresso a cada 1000 linhas
            if i % 1000 == 0:
                _atualizar(task_id, progress=len(uniprot_ids))

        df = df.copy()
        df["UniProt_ID"] = uniprot_ids
        session.sheets[sheet_name] = df

        _atualizar(task_id, status="done", progress=total)
        logger.info(f"ID Mapping task {task_id} concluida — {total} linhas processadas")
    except Exception as e:
        logger.error(f"Erro no mapeamento: {e}", exc_info=True)
        _atualizar(task_id, status="error", error=str(e))
    finally:
        conn.close()
