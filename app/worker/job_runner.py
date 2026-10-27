import os
import json
import logging
from datetime import datetime, timezone
from sqlalchemy import and_, update
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.async_task import AsyncTask
from app.schemas.job import MutationType
from app.processors.missense import process_missense
from app.processors.indel import process_indel
from app.processors.frameshift import process_frameshift
from app.processors.stoploss import process_stoploss
from app.services.esm_service import run_esm_analysis
from app.services.id_mapping_service import run_id_mapping
from app.services.compare_service import run_compare, run_cross_validate
from app.services.session_store import SheetVersionConflict
from app.services.analysis_session import reter_sessao
from app.services.job_summary import gravar_resumo
from app.services.task_attempt import TentativaObsoleta, definir_tentativa, limpar_tentativa

logger = logging.getLogger(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

REF_NP = os.path.join(STORAGE_DIR, "data", "refseqHumanFullNP.fasta")
REF_NM = os.path.join(STORAGE_DIR, "data", "refseqHumanFullNM.fasta")
NM_CDS = os.path.join(STORAGE_DIR, "data", "nm_cds_positions.tsv")

def run_job_by_id(job_id, attempt=None):
    """Executa um Job de processamento bioinformatico de mutacoes

    Com attempt o resultado so e gravado se essa tentativa ainda for a dona do Job
    """
    import uuid
    if isinstance(job_id, str):
        try:
            job_id = uuid.UUID(job_id)
        except ValueError:
            pass

    logger.info(f"Runner iniciando Job: {job_id}")

    # 1. Carrega dados do Job e fecha conexao
    with SyncSessionLocal() as db:
        job = db.get(Job, job_id)
        if not job:
            logger.error(f"Job {job_id} nao encontrado")
            return
        
        # Copia dados necessarios para memoria local
        input_mode = job.input_mode
        input_text = job.input_text
        file_url = job.file_url
        mutation_type = job.mutation_type

    # Variaveis para guardar o resultado do processamento
    out_fasta = None
    out_tsv = None
    out_dbf = None
    out_inframe = None
    out_ext = None
    error_message = None
    status = None

    temp_input_file = None
    try:
        base_storage = os.environ.get("TEST_STORAGE_PATH", "/app/storage")
        
        # resolve arquivo de input
        if input_mode == "text" and input_text:
            temp_input_file = os.path.join(base_storage, "uploads", f"{job_id}_input.txt")
            os.makedirs(os.path.dirname(temp_input_file), exist_ok=True)
            with open(temp_input_file, "w") as f:
                f.write(input_text)
            input_file = temp_input_file
        else:
            input_file = file_url

        if not input_file or not os.path.exists(input_file):
            raise FileNotFoundError(f"Input nao encontrado: {input_file}")

        base = os.path.join(base_storage, "outputs", str(job_id))
        os.makedirs(os.path.dirname(base), exist_ok=True)

        if mutation_type == MutationType.missense:
            out_fasta = f"{base}_output.fasta"
            out_tsv = f"{base}_relation.tsv"
            out_dbf = f"{base}_dbf.fasta"
            resumo = process_missense(input_file, REF_NP, out_fasta, out_tsv, out_dbf)

        elif mutation_type == MutationType.indel:
            out_fasta = f"{base}_output.fasta"
            out_tsv = f"{base}_relation.tsv"
            out_dbf = f"{base}_dbf.fasta"
            resumo = process_indel(input_file, REF_NP, out_fasta, out_tsv, out_dbf)

        elif mutation_type == MutationType.frameshift:
            out_fasta = f"{base}_frameshift.fasta"
            out_inframe = f"{base}_inframe.fasta"
            out_ext = f"{base}_ext.fasta"
            resumo = process_frameshift(input_file, REF_NM, NM_CDS, out_fasta, out_inframe, out_ext)

        elif mutation_type == MutationType.stoploss:
            out_fasta = f"{base}_output.fasta"
            out_tsv = f"{base}_relation.tsv"
            resumo = process_stoploss(input_file, REF_NM, NM_CDS, out_fasta, out_tsv)

        else:
            raise ValueError(f"Mutation type nao suportado: {mutation_type}")

        # Linhas aceitas e rejeitadas ficam disponiveis para o usuario junto das saidas
        gravar_resumo(f"{base}_summary.json", resumo)

        status = JobStatus.COMPLETED
        logger.info(f"Job {job_id} processado com sucesso em memoria")

    except Exception as e:
        logger.error(f"Erro no processamento do Job {job_id}: {e}", exc_info=True)
        status = JobStatus.FAILED
        error_message = str(e)
    finally:
        if temp_input_file and os.path.exists(temp_input_file):
            try:
                os.remove(temp_input_file)
                logger.info(f"Arquivo temporario de input removido: {temp_input_file}")
            except Exception as clean_err:
                logger.warning(f"Erro ao remover arquivo temporario {temp_input_file}: {clean_err}")

    # 2. Persiste os resultados abrindo uma nova conexao curta
    valores = {"status": status, "finished_at": datetime.now(timezone.utc)}
    if status == JobStatus.COMPLETED:
        valores.update(
            output_fasta_path=out_fasta,
            output_dbpepmutref_path=out_tsv,
            output_dbf_path=out_dbf,
            output_inframe_path=out_inframe,
            output_ext_path=out_ext,
        )
    else:
        valores["error_message"] = error_message
    stmt = update(Job).where(Job.id == job_id)
    if attempt is not None:
        # Tentativa liberada pelo reaper nao sobrescreve a tentativa atual
        stmt = stmt.where(Job.attempts == attempt, Job.status == JobStatus.PROCESSING)
    with SyncSessionLocal() as db:
        res = db.execute(stmt.values(**valores))
        db.commit()
    if res.rowcount == 1:
        logger.info(f"Job {job_id} salvo com status {status}")
    else:
        logger.warning(f"Job {job_id}: resultado da tentativa {attempt} descartado, posse perdida")

def run_async_task_by_id(task_id: str, attempt=None):
    """Executa tarefas acessórias de análise (ESM, ID Mapping, Compare)"""
    if attempt is None:
        _executar_async_task(task_id, None)
        return
    definir_tentativa(task_id, attempt)
    try:
        _executar_async_task(task_id, attempt)
    finally:
        limpar_tentativa()


def _executar_async_task(task_id: str, attempt):
    logger.info(f"Runner iniciando AsyncTask: {task_id}")
    payload_data = {}
    
    with SyncSessionLocal() as db:
        task = db.get(AsyncTask, task_id)
        if not task:
            logger.error(f"AsyncTask {task_id} nao encontrada")
            return
        task_type = task.task_type
        session_id = task.session_id
        user_id = str(task.user_id) if task.user_id else None
        if task.payload:
            try:
                payload_data = json.loads(task.payload)
            except Exception as e:
                logger.error(f"Erro ao parsear payload da task {task_id}: {e}")
                task.status = "error"
                task.error = f"Erro no payload: {e}"
                task.finished_at = datetime.now(timezone.utc)
                db.commit()
                return

    # Sessao fica retida durante a execucao e por 24 h depois do fim
    _reter(session_id)
    try:
        if task_type == "esm":
            run_esm_analysis(
                task_id=task_id,
                session_id=session_id,
                sheet_name=payload_data["sheet_name"],
                col_sequence=payload_data["col_sequence"],
                col_position=payload_data["col_position"],
                col_old_aa=payload_data["col_old_aa"],
                col_new_aa=payload_data["col_new_aa"],
                user_email=payload_data.get("user_email"),
                notify_email=payload_data.get("notify_email", False),
                job_id=payload_data.get("job_id"),
                user_id=user_id,
            )
        elif task_type == "id_mapping":
            run_id_mapping(
                task_id=task_id,
                session_id=session_id,
                sheet_name=payload_data["sheet_name"],
                col_origin=payload_data["col_origin"],
                user_id=user_id,
            )
        elif task_type == "compare":
            run_compare(
                task_id=task_id,
                session_id=session_id,
                sheet_a=payload_data["sheet_a"],
                sheet_b=payload_data["sheet_b"],
                col_key=payload_data["col_key"],
                user_id=user_id,
            )
        elif task_type == "crossval":
            run_cross_validate(
                task_id=task_id,
                session_id=session_id,
                sheet_a=payload_data["sheet_a"],
                sheet_b=payload_data["sheet_b"],
                join_keys=payload_data["join_keys"],
                score_col_a=payload_data["score_col_a"],
                score_col_b=payload_data["score_col_b"],
                margin_percentage=payload_data["margin_percentage"],
                higher_is_better=payload_data["higher_is_better"],
                classification_threshold=payload_data.get("classification_threshold", 0.95),
                user_id=user_id,
            )
        else:
            raise ValueError(f"Task type desconhecido: {task_type}")
            
    except TentativaObsoleta as e:
        logger.warning(f"AsyncTask {task_id}: {e}")
    except Exception as e:
        logger.error(f"Erro ao executar AsyncTask {task_id}: {e}", exc_info=True)
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, task_id)
            if not task:
                return
            dona = AsyncTask.id == task_id
            if attempt is not None:
                dona = and_(dona, AsyncTask.attempts == attempt, AsyncTask.status == "running")
            # Conflito de aba nao melhora com nova tentativa
            repetir = task.attempts < task.max_attempts and not isinstance(e, SheetVersionConflict)
            if repetir:
                logger.warning(f"AsyncTask {task_id} falhou na tentativa {task.attempts}/{task.max_attempts}. Resetando para pending para nova tentativa.")
                db.execute(update(AsyncTask).where(dona).values(status="pending", started_at=None, heartbeat_at=None))
                db.commit()
                return
            logger.error(f"AsyncTask {task_id} encerrada como error definitivo ({task.attempts}/{task.max_attempts}).")
            res = db.execute(update(AsyncTask).where(dona).values(
                status="error", error=str(e), finished_at=datetime.now(timezone.utc)
            ))
            db.commit()
            if res.rowcount != 1:
                logger.warning(f"AsyncTask {task_id}: erro da tentativa {attempt} descartado, posse perdida")
                return

        from app.services.esm_service import _registrar_metricas_finais, despachar_notificacao_task
        # Status ja e error, entao a metrica final e gravada sem exigir posse de running
        limpar_tentativa()
        _registrar_metricas_finais(task_id, status="error", error=str(e))
        if payload_data.get("notify_email") and payload_data.get("user_email"):
            despachar_notificacao_task(
                task_id=task_id,
                tipo="error",
                sheet_name=payload_data.get("sheet_name", "analysis"),
                destinatario=payload_data["user_email"],
                job_id=payload_data.get("job_id")
            )
    finally:
        _reter(session_id)


def _reter(session_id: str) -> None:
    try:
        reter_sessao(session_id)
    except Exception as e:
        logger.warning(f"Nao foi possivel estender a retencao da sessao {session_id}: {e}")
