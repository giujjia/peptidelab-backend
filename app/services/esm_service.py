import uuid
import json
import logging
from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_attempt import e_dona
from app.services.analysis_session import obter_sessao
from app.processors.esm_predictor import get_predictor
from app.services.email_service import (
    enviar_email_conclusao_task_sync,
    enviar_email_falha_task_sync
)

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
        if task and not e_dona(task):
            # Tentativa que perdeu a posse nao altera o estado da task
            logger.warning(f"Task {task_id}: gravacao de tentativa obsoleta descartada {list(kwargs)}")
            return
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

def _registrar_metricas_finais(
    task_id: str,
    status: str,
    progress: Optional[int] = None,
    error: Optional[str] = None
):
    """Registra timestamps e métricas de fila e execução em result_metadata e atualiza status final"""
    now_utc = datetime.now(timezone.utc)

    def _norm(dt):
        if dt is None:
            return now_utc
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt

    try:
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, task_id)
            if task and e_dona(task):
                created_at = _norm(task.created_at)
                started_at = _norm(task.started_at)
                finished_at = now_utc

                queue_time = max(0.0, round((started_at - created_at).total_seconds(), 2))
                execution_time = max(0.0, round((finished_at - started_at).total_seconds(), 2))
                total_time = max(0.0, round((finished_at - created_at).total_seconds(), 2))

                meta = {}
                if task.result_metadata:
                    try:
                        meta = json.loads(task.result_metadata)
                    except Exception:
                        meta = {}

                meta["metrics"] = {
                    "created_at": created_at.isoformat(),
                    "started_at": started_at.isoformat(),
                    "finished_at": finished_at.isoformat(),
                    "queue_time_seconds": queue_time,
                    "execution_time_seconds": execution_time,
                    "total_time_seconds": total_time,
                    "attempts": task.attempts or 1,
                    "max_attempts": task.max_attempts or 3
                }
                task.result_metadata = json.dumps(meta)
                db.commit()
    except Exception as meta_err:
        logger.warning(f"Nao foi possivel gravar metricas finais da task {task_id}: {meta_err}")

    # Delegar para _atualizar garantindo compatibilidade e mockabilidade
    kwargs = {"status": status, "finished_at": now_utc}
    if progress is not None:
        kwargs["progress"] = progress
    if error is not None:
        kwargs["error"] = error
    _atualizar(task_id, **kwargs)

def despachar_notificacao_task(
    task_id: str,
    tipo: str,  # "done" ou "error"
    sheet_name: str,
    destinatario: str,
    total_linhas: int = 0,
    job_id: Optional[str] = None
) -> bool:
    """Dispara notificação por e-mail com idempotência e até 2 retentativas em caso de falha de rede"""
    import time

    # Verifica se já foi enviada para evitar duplicatas (idempotência)
    try:
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, task_id)
            if task and task.result_metadata:
                try:
                    meta = json.loads(task.result_metadata)
                    notif_state = meta.get("notification", {})
                    if notif_state.get("status") == "sent":
                        logger.info(f"Notificacao da task {task_id} ja enviada previamente. Ignorando envio duplicado.")
                        return True
                except Exception:
                    pass
    except Exception as db_err:
        logger.debug(f"Aviso ao verificar estado prévio da task {task_id}: {db_err}")

    sucesso = False
    tentativas = 0
    max_send_attempts = 2

    while tentativas < max_send_attempts and not sucesso:
        tentativas += 1
        try:
            if tipo == "done":
                sucesso = enviar_email_conclusao_task_sync(
                    destinatario=destinatario,
                    sheet_name=sheet_name,
                    total_linhas=total_linhas,
                    task_id=task_id,
                    job_id=job_id
                )
            elif tipo == "error":
                sucesso = enviar_email_falha_task_sync(
                    destinatario=destinatario,
                    sheet_name=sheet_name,
                    task_id=task_id,
                    job_id=job_id
                )
            if not sucesso and tentativas < max_send_attempts:
                time.sleep(1.0)
        except Exception as err:
            logger.warning(f"Tentativa {tentativas}/{max_send_attempts} de envio de e-mail falhou para task {task_id}: {err}")
            if tentativas < max_send_attempts:
                time.sleep(1.0)

    # Atualiza metadado da notificação sem tocar no status biológico ou na sessão
    try:
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, task_id)
            if task:
                meta = {}
                if task.result_metadata:
                    try:
                        meta = json.loads(task.result_metadata)
                    except Exception:
                        meta = {}
                meta["notification"] = {
                    "requested": True,
                    "status": "sent" if sucesso else "failed",
                    "recipient": destinatario,
                    "sent_at": datetime.now(timezone.utc).isoformat() if sucesso else None,
                    "attempts": tentativas,
                    "error": None if sucesso else "Falha no provedor de e-mail"
                }
                task.result_metadata = json.dumps(meta)
                db.commit()
    except Exception as db_err:
        logger.debug(f"Aviso ao salvar metadado de notificacao da task {task_id}: {db_err}")

    return sucesso

def _posicao_inteira(valor) -> int:
    # Aceita 3, 3.0 e "3"; rejeita fracionario, vazio e texto sem truncar
    try:
        numero = float(str(valor).strip())
    except (TypeError, ValueError):
        raise ValueError(f"Posicao invalida: {valor!r}")
    if not numero.is_integer():
        raise ValueError(f"Posicao fracionaria: {valor!r}")
    return int(numero)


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
    job_id: Optional[str] = None,
    user_id: Optional[str] = None,
):
    """Itera as linhas da sheet e calcula o ESM-1v score para cada mutacao"""
    session = obter_sessao(session_id, user_id=user_id)
    if not session:
        err_msg = "Sessao expirada ou nao encontrada"
        _registrar_metricas_finais(task_id, status="error", error=err_msg)
        if notify_email and user_email:
            despachar_notificacao_task(
                task_id=task_id, tipo="error", sheet_name=sheet_name,
                destinatario=user_email, job_id=job_id
            )
        return

    df = session.sheets.get(sheet_name)
    if df is None:
        err_msg = f"Sheet '{sheet_name}' nao encontrada"
        _registrar_metricas_finais(task_id, status="error", error=err_msg)
        if notify_email and user_email:
            despachar_notificacao_task(
                task_id=task_id, tipo="error", sheet_name=sheet_name,
                destinatario=user_email, job_id=job_id
            )
        return

    if _obter_status_db(task_id) == "cancelled":
        logger.info(f"ESM-1v task {task_id} cancelada antes da carga do modelo")
        return

    try:
        predictor = get_predictor()
    except Exception as e:
        logger.error(f"Erro ao carregar modelo ESM-1v: {e}", exc_info=True)
        err_msg = f"Erro ao carregar modelo ESM-1v: {e}"
        _registrar_metricas_finais(task_id, status="error", error=err_msg)
        if notify_email and user_email:
            despachar_notificacao_task(
                task_id=task_id, tipo="error", sheet_name=sheet_name,
                destinatario=user_email, job_id=job_id
            )
        return

    if _obter_status_db(task_id) == "cancelled":
        logger.info(f"ESM-1v task {task_id} cancelada antes de iniciar processamento")
        return

    _atualizar(task_id, status="running", started_at=datetime.now(timezone.utc))

    scores = []
    notas = []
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
            pos = _posicao_inteira(row[col_position])
            old_aa = str(row[col_old_aa]).strip().upper()
            new_aa = str(row[col_new_aa]).strip().upper()

            score = predictor.predict(seq, pos, old_aa, new_aa)
            scores.append(round(score, 4))
            notas.append(None)
        except ValueError as ve:
            # Erro biológico esperado por registro (ex: aminoácido inválido, posição fora dos limites, WT divergente)
            logger.warning(f"Linha {i} ignorada no ESM task {task_id} (erro biológico): {ve}")
            scores.append(None)
            notas.append(str(ve))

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
    # Diagnostico por linha so quando alguma linha foi rejeitada
    if any(notas):
        df["Esm1vNote"] = notas
    session.sheets[sheet_name] = df

    _registrar_metricas_finais(task_id, status="done", progress=total)
    logger.info(f"ESM-1v task {task_id} concluida — {total} linhas processadas")

    # 4. Disparo seguro e isolado de e-mail (falhas no provedor não alteram status 'done' nem afetam os dados)
    if notify_email and user_email:
        despachar_notificacao_task(
            task_id=task_id,
            tipo="done",
            sheet_name=sheet_name,
            destinatario=user_email,
            total_linhas=total,
            job_id=job_id
        )

