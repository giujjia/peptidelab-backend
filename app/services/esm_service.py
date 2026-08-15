import uuid
import json
import logging
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.analysis_session import obter_sessao
from app.processors.esm_predictor import get_predictor

logger = logging.getLogger(__name__)

async def criar_task(
    db: AsyncSession,
    session_id: str,
    sheet_name: str,
    col_sequence: str,
    col_position: str,
    col_old_aa: str,
    col_new_aa: str,
    total_rows: int
) -> str:
    """Registra uma nova task de ESM-1v no banco de dados com status pending"""
    task_id = str(uuid.uuid4())
    payload = {
        "sheet_name": sheet_name,
        "col_sequence": col_sequence,
        "col_position": col_position,
        "col_old_aa": col_old_aa,
        "col_new_aa": col_new_aa
    }
    task = AsyncTask(
        id=task_id,
        task_type="esm",
        session_id=session_id,
        status="pending",
        total=total_rows,
        payload=json.dumps(payload),
        max_attempts=3
    )
    db.add(task)
    await db.commit()
    return task_id

async def obter_status(db: AsyncSession, task_id: str) -> Optional[dict]:
    """Recupera o status de uma task diretamente do banco de dados"""
    task = await db.get(AsyncTask, task_id)
    if not task:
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
        if task:
            for key, val in kwargs.items():
                if hasattr(task, key):
                    setattr(task, key, val)
            db.commit()

def run_esm_analysis(
    task_id: str,
    session_id: str,
    sheet_name: str,
    col_sequence: str,
    col_position: str,
    col_old_aa: str,
    col_new_aa: str,
):
    """Itera as linhas da sheet e calcula o ESM-1v score para cada mutacao"""
    session = obter_sessao(session_id)
    if not session:
        _atualizar(task_id, status="error", error="Sessao expirada ou nao encontrada")
        return

    df = session.sheets.get(sheet_name)
    if df is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_name}' nao encontrada")
        return

    try:
        predictor = get_predictor()
    except Exception as e:
        _atualizar(task_id, status="error", error=f"Erro ao carregar modelo ESM-1v: {e}")
        return

    _atualizar(task_id, status="running")

    scores = []
    total = len(df)

    for i, row in df.iterrows():
        try:
            seq = str(row[col_sequence]).strip()
            pos = int(row[col_position])
            old_aa = str(row[col_old_aa]).strip().upper()
            new_aa = str(row[col_new_aa]).strip().upper()

            score = predictor.predict(seq, pos, old_aa, new_aa)
            scores.append(round(score, 4))
        except Exception as e:
            logger.warning(f"Linha {i} ignorada no ESM task {task_id}: {e}")
            scores.append(None)

        if i % 10 == 0 or len(scores) == total:
            _atualizar(task_id, progress=len(scores))

    df = df.copy()
    df["Esm1vScore"] = scores
    session.sheets[sheet_name] = df

    _atualizar(task_id, status="done", progress=total)
    logger.info(f"ESM-1v task {task_id} concluida — {total} linhas processadas")
