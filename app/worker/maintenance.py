import os
import shutil
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, delete
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.user import User
from app.models.session import Session
from app.models.email_verification import EmailVerification
from app.models.password_reset import PasswordReset
from app.models.async_task import AsyncTask
from app.services.analysis_session import limpar_sessoes_expiradas
from app.services.job_lifecycle import JobLifecycleService

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STORAGE_PATH = os.environ.get("TEST_STORAGE_PATH", os.path.join(PROJECT_ROOT, "storage"))

def reap_stuck_tasks():
    """Identifica e destrava ou falha tarefas que pararam de atualizar heartbeat"""
    limite_heartbeat = datetime.now(timezone.utc) - timedelta(minutes=2)
    
    with SyncSessionLocal() as db:
        # 1. Reaper de Jobs
        stmt_jobs = select(Job).where(
            Job.status == JobStatus.PROCESSING,
            Job.heartbeat_at < limite_heartbeat
        )
        jobs_stuck = db.execute(stmt_jobs).scalars().all()
        for job in jobs_stuck:
            if job.attempts < job.max_attempts:
                logger.warning(f"Reaper: resetando Job {job.id} para PENDING (tentativa {job.attempts}/{job.max_attempts})")
                job.status = JobStatus.PENDING
                job.started_at = None
                job.heartbeat_at = None
            else:
                logger.error(f"Reaper: falhando Job {job.id} por excesso de tentativas ({job.attempts}/{job.max_attempts})")
                job.status = JobStatus.FAILED
                job.error_message = "Heartbeat expirado / Excesso de tentativas do worker"
                job.finished_at = datetime.now(timezone.utc)
        
        # 2. Reaper de AsyncTasks
        stmt_tasks = select(AsyncTask).where(
            AsyncTask.status == "running",
            AsyncTask.heartbeat_at < limite_heartbeat
        )
        tasks_stuck = db.execute(stmt_tasks).scalars().all()
        for task in tasks_stuck:
            if task.attempts < task.max_attempts:
                logger.warning(f"Reaper: resetando AsyncTask {task.id} para pending (tentativa {task.attempts}/{task.max_attempts})")
                task.status = "pending"
                task.started_at = None
                task.heartbeat_at = None
            else:
                logger.error(f"Reaper: falhando AsyncTask {task.id} por excesso de tentativas ({task.attempts}/{task.max_attempts})")
                task.status = "error"
                task.error = "Heartbeat expirado / Excesso de tentativas do worker"
                task.finished_at = datetime.now(timezone.utc)
                if task.payload:
                    try:
                        import json
                        p_data = json.loads(task.payload)
                        if p_data.get("notify_email") and p_data.get("user_email"):
                            from app.services.esm_service import despachar_notificacao_task
                            despachar_notificacao_task(
                                task_id=task.id,
                                tipo="error",
                                sheet_name=p_data.get("sheet_name", "analysis"),
                                destinatario=p_data["user_email"],
                                job_id=p_data.get("job_id")
                            )
                    except Exception as notif_err:
                        logger.error(f"Reaper: erro ao notificar falha da task {task.id}: {notif_err}")
                
        db.commit()

def run_sessions_cleanup():
    """Remove arquivos SQLite de sessões locais expiradas (inatividade > 24h)"""
    try:
        logger.info("Maintenance: iniciando limpeza de sessões analíticas expiradas")
        limpar_sessoes_expiradas()
    except Exception as e:
        logger.error(f"Maintenance: erro ao limpar sessões expiradas: {e}")

def cleanup_stale_guest_dirs():
    """Remove diretórios temporários na pasta guest criados há mais de 1 hora"""
    guest_base = os.path.join(STORAGE_PATH, "guest")
    if not os.path.exists(guest_base):
        return

    limite_tempo = datetime.now().timestamp() - 3600  # 1 hora
    removidos = 0
    try:
        for entry in os.scandir(guest_base):
            if entry.is_dir():
                try:
                    if entry.stat().st_mtime < limite_tempo:
                        shutil.rmtree(entry.path, ignore_errors=True)
                        removidos += 1
                except Exception as dir_err:
                    logger.warning(f"Falha ao remover pasta guest órfã {entry.path}: {dir_err}")
        if removidos > 0:
            logger.info(f"Maintenance Guest GC: {removidos} pastas temporárias/guest antigas removidas.")
    except Exception as e:
        logger.error(f"Maintenance: erro na varredura de pastas guest: {e}")

def cleanup_orphan_uploads():
    """Varre uploads/ e remove arquivos órfãos sem Job associado criados há mais de 24 horas"""
    uploads_base = os.path.join(STORAGE_PATH, "uploads")
    if not os.path.exists(uploads_base):
        return

    limite_tempo = datetime.now().timestamp() - 86400  # 24 horas
    with SyncSessionLocal() as db:
        stmt = select(Job.file_url).where(Job.file_url.isnot(None))
        active_urls = set(db.execute(stmt).scalars().all())

    removidos = 0
    try:
        for root, _, files in os.walk(uploads_base):
            for file_name in files:
                file_path = os.path.join(root, file_name)
                try:
                    stat = os.stat(file_path)
                    if stat.st_mtime < limite_tempo and file_path not in active_urls:
                        os.remove(file_path)
                        removidos += 1
                except Exception:
                    pass
        if removidos > 0:
            logger.info(f"Maintenance Uploads GC: {removidos} arquivos de upload órfãos removidos.")
    except Exception as e:
        logger.error(f"Maintenance: erro no expurgo de uploads órfãos: {e}")

def run_purge_failed_jobs(days: int = 7):
    """Remove arquivos e expurga do banco jobs marcados como FAILED há mais de X dias"""
    limite = datetime.now(timezone.utc) - timedelta(days=days)
    with SyncSessionLocal() as db:
        stmt = select(Job).where(Job.status == JobStatus.FAILED, Job.created_at < limite)
        failed_jobs = db.execute(stmt).scalars().all()
        removidos = 0
        for job in failed_jobs:
            paths = [
                job.file_url,
                job.output_fasta_path,
                job.output_dbf_path,
                job.output_dbpepmutref_path,
                job.output_inframe_path,
                job.output_ext_path
            ]
            for path in paths:
                if path and os.path.exists(path):
                    try:
                        os.remove(path)
                    except Exception:
                        pass
            db.delete(job)
            removidos += 1
        db.commit()
        if removidos > 0:
            logger.info(f"Maintenance Failed Jobs Purge: {removidos} jobs com falha expurgados.")

def run_purge_old_jobs(days: int = 60):
    """Remove fisicamente arquivos e deleta jobs criados há 60+ dias via JobLifecycleService"""
    with SyncSessionLocal() as db:
        expurgados = JobLifecycleService.purge_expired_jobs_sync(db, days=days)
        logger.info(f"Maintenance Job Purge concluído: {expurgados} jobs expurgados.")

def run_purge_deleted_accounts():
    """Remove fisicamente arquivos e deleta permanentemente usuários soft-deleted há 60+ dias"""
    limite = datetime.now(timezone.utc) - timedelta(days=60)
    logger.info(f"Maintenance Purge: verificando contas deletadas antes de {limite}")
    
    with SyncSessionLocal() as db:
        stmt_users = select(User).where(User.deleted_at < limite)
        usuarios = db.execute(stmt_users).scalars().all()
        
        for user in usuarios:
            logger.info(f"Maintenance Purge: expurgando usuário {user.id} ({user.email})")
            
            # 1. Remover arquivos físicos e registros de Jobs
            stmt_jobs = select(Job).where(Job.user_id == user.id)
            jobs = db.execute(stmt_jobs).scalars().all()
            for job in jobs:
                paths = [
                    job.file_url,
                    job.output_fasta_path,
                    job.output_dbf_path,
                    job.output_dbpepmutref_path,
                    job.output_inframe_path,
                    job.output_ext_path
                ]
                for path in paths:
                    if path and os.path.exists(path):
                        try:
                            os.remove(path)
                            logger.info(f"Maintenance Purge: arquivo removido {path}")
                        except Exception as file_err:
                            logger.warning(f"Maintenance Purge: falha ao remover {path}: {file_err}")
                db.delete(job)
            
            # 2. Remover diretório de storage exclusivo do usuário se existir
            user_dir = os.path.join(STORAGE_PATH, "users", str(user.id))
            if os.path.exists(user_dir):
                try:
                    shutil.rmtree(user_dir)
                    logger.info(f"Maintenance Purge: pasta de usuário removida {user_dir}")
                except Exception as dir_err:
                    logger.warning(f"Maintenance Purge: falha ao remover pasta {user_dir}: {dir_err}")

            # 3. Remover registros dependentes em tabelas filhas (evita ForeignKeyViolation)
            db.execute(delete(Session).where(Session.user_id == user.id))
            db.execute(delete(EmailVerification).where(EmailVerification.user_id == user.id))
            db.execute(delete(PasswordReset).where(PasswordReset.user_id == user.id))

            # 4. Deletar permanentemente o usuário
            db.delete(user)
            
        db.commit()
    logger.info("Maintenance Purge: finalizado")

def check_storage_health_and_alert():
    """Verifica a utilização do disco e emite alertas se passar de 80%"""
    try:
        total, used, free = shutil.disk_usage(STORAGE_PATH if os.path.exists(STORAGE_PATH) else "/")
        percent_used = (used / total) * 100
        logger.info(f"Storage Health: {percent_used:.1f}% usado ({used // (1024*1024)} MB / {total // (1024*1024)} MB). Livre: {free // (1024*1024)} MB")
        if percent_used >= 80.0:
            logger.warning(f"ALERTA CRÍTICO DE ARMAZENAMENTO: Disco em {percent_used:.1f}%! Executando limpezas emergenciais...")
            cleanup_stale_guest_dirs()
            run_sessions_cleanup()
    except Exception as e:
        logger.error(f"Erro ao checar status de armazenamento: {e}")
