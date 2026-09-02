import uuid
import json
import logging
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.analysis_session import obter_sessao
from app.processors.esm_predictor import get_predictor
from app.services.email_service import enviar_email_conclusao_task_sync

logger = logging.getLogger(__name__)

async def criar_task(
    db: AsyncSession,
    session_id: str,
    sheet_name: str,
    col_sequence: str,
    col_position: str,
    col_old_aa: str,
    col_new_aa: str,
    total_rows: int,
    user_id: Optional[str] = None,
    user_email: Optional[str] = None,
    notify_email: bool = False,
    job_id: Optional[str] = None
) -> str:
    """Registra uma nova task de ESM-1v no banco de dados com status pending"""
    task_id = str(uuid.uuid4())
    payload = {
        "sheet_name": sheet_name,
        "col_sequence": col_sequence,
        "col_position": col_position,
        "col_old_aa": col_old_aa,
        "col_new_aa": col_new_aa,
        "user_email": user_email,
        "notify_email": notify_email,
        "job_id": job_id
    }
    task = AsyncTask(
        id=task_id,
        task_type="esm",
        session_id=session_id,
        user_id=user_id,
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
        "processed": task.progress,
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

def _obter_status_db(task_id: str) -> Optional[str]:
    """Consulta o status mais atual da task no banco de dados de forma síncrona"""
    with SyncSessionLocal() as db:
        task = db.get(AsyncTask, task_id)
        return task.status if task else None

def run_esm_analysis(
    task_id: str,
    session_id: str,
    sheet_name: str,
    col_sequence: str,
    col_position: str,
    col_old_aa: str,
    col_new_aa: str,
    user_email: Optional[str] = None,
    notify_email: bool = False,
    job_id: Optional[str] = None
):
    """Itera as linhas da sheet e calcula o ESM-1v score para cada mutacao"""
    session = obter_sessao(session_id)
    if not session:
        _atualizar(task_id, status="error", error="Sessao expirada ou nao encontrada", finished_at=datetime.now(timezone.utc))
        return

    df = session.sheets.get(sheet_name)
    if df is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_name}' nao encontrada", finished_at=datetime.now(timezone.utc))
        return

    try:
        predictor = get_predictor()
    except Exception as e:
        logger.error(f"Erro ao carregar modelo ESM-1v: {e}", exc_info=True)
        _atualizar(task_id, status="error", error=f"Erro ao carregar modelo ESM-1v: {e}", finished_at=datetime.now(timezone.utc))
        return

    _atualizar(task_id, status="running", started_at=datetime.now(timezone.utc))

    scores = []
    total = len(df)

    for i, (_, row) in enumerate(df.iterrows()):
        # 1. Checa cancelamento a cada 10 linhas
        if i % 10 == 0:
            current_status = _obter_status_db(task_id)
            if current_status == "cancelled":
                logger.info(f"ESM-1v task {task_id} interrompida por cancelamento do usuario na linha {i}")
                return

        try:
            seq = str(row[col_sequence]).strip()
            pos = int(row[col_position])
            old_aa = str(row[col_old_aa]).strip().upper()
            new_aa = str(row[col_new_aa]).strip().upper()

            score = predictor.predict(seq, pos, old_aa, new_aa)
            scores.append(round(score, 4))
        except ValueError as ve:
            # Erro biológico esperado por registro (ex: aminoácido inválido, posição fora dos limites, WT divergente)
            logger.warning(f"Linha {i} ignorada no ESM task {task_id} (erro biológico): {ve}")
            scores.append(None)
        # Qualquer outra exceção (IndexError, KeyError, CUDA OOM, bug de código) quebrará e cairá no runner geral

        if (i + 1) % 10 == 0 or (i + 1) == total:
            _atualizar(task_id, progress=i + 1)

    # 2. Checagem final de cancelamento antes de gravar na sessão
    final_status = _obter_status_db(task_id)
    if final_status == "cancelled":
        logger.info(f"ESM-1v task {task_id} cancelada antes da persistencia dos resultados")
        return

    # 3. Gravação atômica na sessão
    df = df.copy()
    df["Esm1vScore"] = scores
    session.sheets[sheet_name] = df

    _atualizar(task_id, status="done", progress=total, finished_at=datetime.now(timezone.utc))
    logger.info(f"ESM-1v task {task_id} concluida — {total} linhas processadas")

    # 4. Disparo seguro e isolado de e-mail
    if notify_email and user_email:
        try:
            logger.info(f"Enviando e-mail de conclusao da task {task_id} para {user_email}")
            enviar_email_conclusao_task_sync(
                destinatario=user_email,
                sheet_name=sheet_name,
                total_linhas=total,
                job_id=job_id
            )
        except Exception as e:
            logger.exception(f"Falha ao enviar e-mail de conclusao da task {task_id}: {e}")

