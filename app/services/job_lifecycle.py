import uuid
import os
import logging
from typing import Any, Tuple
from pathlib import Path
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from app.models.job import Job, JobStatus
from app.services.job_cleanup import JobCleanupService, JobDeletionResult

logger = logging.getLogger(__name__)

def get_cleanup_service() -> JobCleanupService:
    from app.core.config import settings
    storage_root = os.environ.get("TEST_STORAGE_PATH", getattr(settings, "STORAGE_DIR", "/app/storage"))
    return JobCleanupService(Path(storage_root))

MSG_EM_EXECUCAO = "Job em processamento; aguarde a conclusão para excluí-lo."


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
                return False, "Job não encontrado ou acesso não autorizado", JobDeletionResult()

        result = await db.execute(
            select(Job).where(Job.id == job_id, Job.user_id == user_id)
        )
        job = result.scalars().first()
        if not job:
            return False, "Job não encontrado ou acesso não autorizado", JobDeletionResult()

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
            return True, "Job e arquivos excluídos com sucesso", deletion_result

        deletion_result = cleanup_service.delete_job_files(job)

        if not deletion_result.is_success:
            logger.error(
                f"Deleção incompleta para job {job_id}: failed={deletion_result.failed}, "
                f"violations={deletion_result.security_violations}. Registro mantido no DB."
            )
            return False, "Falha na exclusão dos arquivos físicos do job. O registro foi mantido para retenção.", deletion_result

        await db.delete(job)
        await db.commit()
        logger.info(f"Job {job_id} e seus arquivos foram excluídos com sucesso do banco e disk.")
        return True, "Job e arquivos excluídos com sucesso", deletion_result

    @staticmethod
    def purge_expired_jobs_sync(db_session, days: int = 60) -> int:
        """
        Rotina síncrona para workers de manutenção. Expurga jobs criados há 60+ dias.
        Preserva registros cujos arquivos falharem ou apresentarem violação de segurança.
        """
        limite = datetime.now(timezone.utc) - timedelta(days=days)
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
