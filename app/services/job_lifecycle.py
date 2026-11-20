import uuid
import os
import logging
from typing import Any
from pathlib import Path
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from app.models.job import Job, JobStatus
from app.services.job_cleanup import JobCleanupService, JobDeletionResult

logger = logging.getLogger(__name__)

def get_cleanup_service() -> JobCleanupService:
    from app.core.references import get_storage_dir
    return JobCleanupService(Path(get_storage_dir()))

MSG_EM_EXECUCAO = "Job is currently processing; wait for completion before deleting it."


class JobLifecycleService:
    @staticmethod
    async def delete_user_job(db: AsyncSession, job_id: Any, user_id: Any) -> tuple[bool, str, JobDeletionResult]:
        """
        Deleta job do usuário de forma consistente/retryable.
        Job em execucao nao e excluido. Job pendente sai do banco antes dos arquivos, por delete
        condicional, para o worker nao reivindica-lo; os demais so saem depois dos arquivos
        """
        if isinstance(job_id, str):
            try:
                job_id = uuid.UUID(job_id)
            except ValueError:
                return False, "Job not found or access denied", JobDeletionResult()

        result = await db.execute(
            select(Job).where(Job.id == job_id, Job.user_id == user_id)
        )
        job = result.scalars().first()
        if not job:
            return False, "Job not found or access denied", JobDeletionResult()

        if job.status == JobStatus.PROCESSING:
            return False, MSG_EM_EXECUCAO, JobDeletionResult()

        cleanup_service = get_cleanup_service()
        if job.status == JobStatus.PENDING:
            res = await db.execute(delete(Job).where(Job.id == job_id, Job.status == JobStatus.PENDING))
            await db.commit()
            if res.rowcount != 1:
                return False, MSG_EM_EXECUCAO, JobDeletionResult()
            # Falha aqui deixa arquivo orfao, que a reconciliacao diaria remove
            deletion_result = cleanup_service.delete_job_files(job)
            logger.info(f"Job pendente {job_id} cancelado e excluido: {deletion_result}")
            return True, "Job and files deleted successfully", deletion_result

        deletion_result = cleanup_service.delete_job_files(job)

        if not deletion_result.is_success:
            logger.error(
                f"Deleção incompleta para job {job_id}: failed={deletion_result.failed}, "
                f"violations={deletion_result.security_violations}. Registro mantido no DB."
            )
            return False, "Failed to delete physical job files. The record was retained.", deletion_result

        await db.delete(job)
        await db.commit()
        logger.info(f"Job {job_id} e seus arquivos foram excluídos com sucesso do banco e disk.")
        return True, "Job and files deleted successfully", deletion_result

    @staticmethod
    def purge_expired_jobs_sync(db_session, days: int = None) -> int:
        """
        Rotina síncrona para workers de manutenção. Expurga jobs criados há mais de X dias.
        Preserva registros cujos arquivos falharem ou apresentarem violação de segurança.
        """
        from app.core.config import settings
        retention_days = settings.JOB_RETENTION_DAYS if days is None else days
        limite = datetime.now(timezone.utc) - timedelta(days=retention_days)
        logger.info(f"Maintenance Job Purge: buscando jobs criados antes de {limite}")

        # Job ainda na fila ou em execucao nunca e expurgado por idade
        stmt = select(Job).where(Job.created_at < limite, Job.status.notin_((JobStatus.PENDING, JobStatus.PROCESSING)))
        jobs = db_session.execute(stmt).scalars().all()
        
        cleanup_service = get_cleanup_service()
        expurgados = 0

        for job in jobs:
            result = cleanup_service.delete_job_files(job)
            if result.is_success:
                db_session.delete(job)
                expurgados += 1
            else:
                logger.error(f"Maintenance Purge: Job {job.id} preservado no DB devido a falha/violação nos arquivos: {result}")

        db_session.commit()
        logger.info(f"Maintenance Job Purge: {expurgados} jobs antigos expurgados com sucesso.")
        return expurgados
