import os
import logging
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.user import User
from app.models.async_task import AsyncTask
from app.services.analysis_session import limpar_sessoes_expiradas

logger = logging.getLogger(__name__)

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
                
        db.commit()

def run_sessions_cleanup():
    """Remove arquivos SQLite de sessões locais expiradas"""
    try:
        logger.info("Maintenance: iniciando limpeza de sessoes expiradas")
        limpar_sessoes_expiradas()
    except Exception as e:
        logger.error(f"Maintenance: erro ao limpar sessoes expiradas: {e}")

def run_purge_deleted_accounts():
    """Remove fisicamente arquivos e deleta permanentemente usuarios soft-deleted ha 60+ dias"""
    limite = datetime.now(timezone.utc) - timedelta(days=60)
    logger.info(f"Maintenance Purge: verificando contas deletadas antes de {limite}")
    
    with SyncSessionLocal() as db:
        stmt_users = select(User).where(User.deleted_at < limite)
        usuarios = db.execute(stmt_users).scalars().all()
        
        for user in usuarios:
            logger.info(f"Maintenance Purge: expurgando usuario {user.id} ({user.email})")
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
                
            db.delete(user)
            
        db.commit()
    logger.info("Maintenance Purge: finalizado")

def run_purge_old_jobs():
    """Remove fisicamente arquivos e deleta jobs criados ha 60+ dias via JobLifecycleService"""
    from app.services.job_lifecycle import JobLifecycleService
    with SyncSessionLocal() as db:
        expurgados = JobLifecycleService.purge_expired_jobs_sync(db, days=60)
        logger.info(f"Maintenance Job Purge concluído: {expurgados} jobs expurgados.")
