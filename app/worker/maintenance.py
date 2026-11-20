import os
import shutil
import logging
import time
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, delete, update, or_, func
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.user import User
from app.models.session import Session
from app.models.email_verification import EmailVerification
from app.models.password_reset import PasswordReset
from app.models.async_task import AsyncTask
from app.services.analysis_session import limpar_sessoes_expiradas
from app.services.job_lifecycle import JobLifecycleService, get_cleanup_service
from app.models.email_log import EmailLog
from app.models.email_rate_limit import EmailRateLimit
from app.models.rate_limit_counter import RateLimitCounter
from app.services.email_usage_service import gerar_hash_email

logger = logging.getLogger(__name__)

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STORAGE_PATH = os.environ.get("TEST_STORAGE_PATH", os.path.join(PROJECT_ROOT, "storage"))

def _liberar_parados(db, model, ativo, pendente, falho, campo_erro, limite):
    """Libera ou falha registros parados; devolve os que viraram falha nesta chamada"""
    parados = db.execute(select(model).where(
        model.status == ativo,
        or_(model.heartbeat_at < limite, model.heartbeat_at.is_(None))
    )).scalars().all()
    falhos = []
    for item in parados:
        # So age se ninguem renovou o heartbeat nem trocou de tentativa desde a leitura
        cond = [model.id == item.id, model.status == ativo, model.attempts == item.attempts]
        cond.append(model.heartbeat_at.is_(None) if item.heartbeat_at is None else model.heartbeat_at == item.heartbeat_at)
        if item.attempts < item.max_attempts:
            valores = {"status": pendente, "started_at": None, "heartbeat_at": None}
        else:
            valores = {"status": falho, campo_erro: "Heartbeat expired / Worker max attempts exceeded",
                       "finished_at": datetime.now(timezone.utc)}
        res = db.execute(update(model).where(*cond).values(**valores))
        if res.rowcount != 1:
            continue
        if valores["status"] == pendente:
            logger.warning(f"Reaper: resetando {model.__name__} {item.id} para {pendente} (tentativa {item.attempts}/{item.max_attempts})")
        else:
            logger.error(f"Reaper: falhando {model.__name__} {item.id} por excesso de tentativas ({item.attempts}/{item.max_attempts})")
            falhos.append((item.id, getattr(item, "payload", None)))
    db.commit()
    return falhos


def reap_stuck_tasks():
    """Identifica e destrava ou falha tarefas que pararam de atualizar heartbeat"""
    limite_heartbeat = datetime.now(timezone.utc) - timedelta(minutes=2)

    with SyncSessionLocal() as db:
        _liberar_parados(db, Job, JobStatus.PROCESSING, JobStatus.PENDING, JobStatus.FAILED,
                         "error_message", limite_heartbeat)
        tasks_falhas = _liberar_parados(db, AsyncTask, "running", "pending", "error",
                                        "error", limite_heartbeat)

    for task_id, payload in tasks_falhas:
        if not payload:
            continue
        try:
            import json
            p_data = json.loads(payload)
            if p_data.get("notify_email") and p_data.get("user_email"):
                from app.services.esm_service import despachar_notificacao_task
                despachar_notificacao_task(
                    task_id=task_id,
                    tipo="error",
                    sheet_name=p_data.get("sheet_name", "analysis"),
                    destinatario=p_data["user_email"],
                    job_id=p_data.get("job_id")
                )
        except Exception as notif_err:
            logger.error(f"Reaper: erro ao notificar falha da task {task_id}: {notif_err}")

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
    """Expurga jobs FAILED cuja falha tem mais de X dias; registro fica se algum arquivo nao sair"""
    limite = datetime.now(timezone.utc) - timedelta(days=days)
    # Marco e a falha; registros legados sem finished_at usam a ultima atualizacao
    marco = func.coalesce(Job.finished_at, Job.updated_at, Job.created_at)
    cleanup = get_cleanup_service()
    with SyncSessionLocal() as db:
        failed_jobs = db.execute(select(Job).where(Job.status == JobStatus.FAILED, marco < limite)).scalars().all()
        removidos = 0
        for job in failed_jobs:
            resultado = cleanup.delete_job_files(job)
            if not resultado.is_success:
                logger.error(f"Maintenance Failed Jobs Purge: Job {job.id} preservado, arquivos nao removidos: {resultado}")
                continue
            db.delete(job)
            removidos += 1
        db.commit()
        if removidos > 0:
            logger.info(f"Maintenance Failed Jobs Purge: {removidos} jobs com falha expurgados.")


def run_purge_old_jobs(days: int = 14):
    """Remove fisicamente arquivos e deleta jobs criados ha mais de X dias via JobLifecycleService"""
    with SyncSessionLocal() as db:
        expurgados = JobLifecycleService.purge_expired_jobs_sync(db, days=days)
        logger.info(f"Maintenance Job Purge concluído: {expurgados} jobs expurgados.")


def run_purge_deleted_accounts(days: int = 60):
    """Expurga contas desativadas ha mais de X dias com todos os dados ligados a elas

    Se algum arquivo de Job nao puder ser removido, a conta fica para a proxima rodada
    """
    limite = datetime.now(timezone.utc) - timedelta(days=days)
    logger.info(f"Maintenance Purge: verificando contas deletadas antes de {limite}")
    cleanup = get_cleanup_service()

    with SyncSessionLocal() as db:
        usuarios = db.execute(select(User).where(User.deleted_at < limite)).scalars().all()

        for user in usuarios:
            logger.info(f"Maintenance Purge: expurgando usuário {user.id}")

            # 1. Arquivos e registros de Jobs pelo servico de caminhos seguros
            jobs = db.execute(select(Job).where(Job.user_id == user.id)).scalars().all()
            falhas = [job.id for job in jobs if not cleanup.delete_job_files(job).is_success]
            if falhas:
                logger.error(f"Maintenance Purge: usuario {user.id} preservado, arquivos de {len(falhas)} job(s) nao removidos")
                continue
            for job in jobs:
                db.delete(job)

            # 2. Remover diretório de storage exclusivo do usuário se existir
            user_dir = os.path.join(STORAGE_PATH, "users", str(user.id))
            if os.path.exists(user_dir):
                try:
                    shutil.rmtree(user_dir)
                    logger.info(f"Maintenance Purge: pasta de usuário removida {user_dir}")
                except Exception as dir_err:
                    logger.warning(f"Maintenance Purge: falha ao remover pasta {user_dir}: {dir_err}")

            # 3. Tarefas de analise (user_id sem FK), registros de autenticacao e de e-mail da conta
            db.execute(delete(AsyncTask).where(AsyncTask.user_id == str(user.id)))
            db.execute(delete(Session).where(Session.user_id == user.id))
            db.execute(delete(EmailVerification).where(EmailVerification.user_id == user.id))
            db.execute(delete(PasswordReset).where(PasswordReset.user_id == user.id))
            email_hash = gerar_hash_email(user.email)
            db.execute(delete(EmailLog).where(EmailLog.recipient_hash == email_hash))
            db.execute(delete(EmailRateLimit).where(EmailRateLimit.key.in_(
                (f"email_cooldown:{email_hash}", f"email_daily:{email_hash}"))))

            # 4. Deletar permanentemente o usuário
            db.delete(user)

        db.commit()
    logger.info("Maintenance Purge: finalizado")


# Retencao de registros sem dono ativo; valores escolhidos no C16 e documentados
RETENCAO_AUTH_DIAS = 7
RETENCAO_EMAIL_LOG_DIAS = 400


def run_purge_expired_records(task_days: int = 14):
    """Remove sessoes e tokens vencidos, limites de e-mail expirados, logs antigos e tarefas terminadas"""
    agora = datetime.now(timezone.utc)
    limite_auth = agora - timedelta(days=RETENCAO_AUTH_DIAS)
    with SyncSessionLocal() as db:
        sessoes = db.execute(delete(Session).where(or_(
            Session.expires_at < limite_auth, Session.revoked_at < limite_auth))).rowcount
        verificacoes = db.execute(delete(EmailVerification).where(or_(
            EmailVerification.expires_at < limite_auth, EmailVerification.used_at < limite_auth))).rowcount
        resets = db.execute(delete(PasswordReset).where(or_(
            PasswordReset.expires_at < limite_auth, PasswordReset.used_at < limite_auth))).rowcount
        limites = db.execute(delete(EmailRateLimit).where(EmailRateLimit.expires_at < agora)).rowcount
        rate_limits = db.execute(delete(RateLimitCounter).where(RateLimitCounter.reset_at <= time.time())).rowcount
        logs = db.execute(delete(EmailLog).where(
            EmailLog.created_at < agora - timedelta(days=RETENCAO_EMAIL_LOG_DIAS))).rowcount
        # Tarefa ativa nunca e removida; terminadas seguem a retencao dos Jobs
        tarefas = db.execute(delete(AsyncTask).where(
            AsyncTask.status.in_(("done", "error", "cancelled")),
            func.coalesce(AsyncTask.finished_at, AsyncTask.created_at) < agora - timedelta(days=task_days),
        )).rowcount
        db.commit()
    logger.info(f"Maintenance Records Purge: sessoes={sessoes} verificacoes={verificacoes} resets={resets} "
                f"limites={limites} rate_limits={rate_limits} email_logs={logs} tarefas={tarefas}")


def cleanup_orphan_outputs():
    """Remove saidas com mais de 24 h cujo Job nao existe mais"""
    pasta = get_cleanup_service().outputs_dir()
    if not pasta.is_dir():
        return
    limite_tempo = datetime.now().timestamp() - 86400
    with SyncSessionLocal() as db:
        existentes = {str(i) for i in db.execute(select(Job.id)).scalars().all()}
    removidos = 0
    for arquivo in pasta.iterdir():
        try:
            if not arquivo.is_file() or arquivo.is_symlink() or arquivo.stat().st_mtime >= limite_tempo:
                continue
            job_id = arquivo.name.split("_", 1)[0]
            if job_id not in existentes:
                arquivo.unlink()
                removidos += 1
        except OSError as e:
            logger.warning(f"Maintenance Outputs GC: falha ao avaliar {arquivo.name}: {e}")
    if removidos:
        logger.info(f"Maintenance Outputs GC: {removidos} saidas sem Job removidas.")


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
