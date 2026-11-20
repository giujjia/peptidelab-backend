import sys
import os
import time
import logging
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from sqlalchemy import update

# Garante importação correta do diretório app
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.core.config import settings
from app.core.references import publicacao_em_andamento
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.async_task import AsyncTask
from app.worker.job_runner import run_job_by_id, run_async_task_by_id
from app.services.esm_service import retomar_notificacoes_pendentes
from app.worker.maintenance import (
    reap_stuck_tasks,
    run_sessions_cleanup,
    run_purge_deleted_accounts,
    run_purge_old_jobs,
    run_purge_failed_jobs,
    cleanup_stale_guest_dirs,
    cleanup_orphan_uploads,
    cleanup_orphan_outputs,
    run_purge_expired_records,
    check_storage_health_and_alert
)

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("peptidelab-worker")

shutdown_requested = threading.Event()

class HeartbeatUpdater:
    """Renova o heartbeat apenas enquanto a tentativa ainda for dona do registro"""

    def __init__(self, model_class, entity_id, attempt, active_status, interval=15):
        self.model_class = model_class
        self.entity_id = entity_id
        self.attempt = attempt
        self.active_status = active_status
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def start(self):
        self.thread.start()

    def stop(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)

    def beat(self) -> bool:
        """Atualiza o heartbeat; False quando a tentativa perdeu a posse"""
        model = self.model_class
        with SyncSessionLocal() as db:
            res = db.execute(
                update(model)
                .where(model.id == self.entity_id, model.attempts == self.attempt, model.status == self.active_status)
                .values(heartbeat_at=datetime.now(timezone.utc))
            )
            db.commit()
            return res.rowcount == 1

    def _run(self):
        while not self.stop_event.wait(self.interval):
            try:
                if not self.beat():
                    logger.warning(f"Heartbeat encerrado: {self.entity_id} tentativa {self.attempt} perdeu a posse")
                    return
            except Exception as e:
                logger.debug(f"Heartbeat error for {self.entity_id}: {e}")


# Classes de trabalho disputadas pelas vagas do worker
CLASSES = {
    "job": (Job, JobStatus.PENDING, JobStatus.PROCESSING),
    "task": (AsyncTask, "pending", "running"),
}


def claim_next(db, classe: str, skip_task_types=()):
    """Reivindica o pendente mais antigo da classe; devolve (id, tentativa, tipo) ou None"""
    model, pendente, ativo = CLASSES[classe]
    query = db.query(model).filter(model.status == pendente)
    if classe == "task" and skip_task_types:
        query = query.filter(model.task_type.notin_(skip_task_types))
    query = query.order_by(model.created_at.asc())
    if db.bind.dialect.name != "sqlite":
        query = query.with_for_update(skip_locked=True)
    item = query.limit(1).first()
    if not item:
        return None
    tentativa = item.attempts + 1
    agora = datetime.now(timezone.utc)
    # Update condicional garante um unico dono mesmo sem trava de linha
    res = db.execute(
        update(model)
        .where(model.id == item.id, model.status == pendente, model.attempts == item.attempts)
        .values(status=ativo, started_at=agora, heartbeat_at=agora, attempts=tentativa)
    )
    db.commit()
    if res.rowcount != 1:
        return None
    tipo = "job" if classe == "job" else item.task_type
    return item.id, tentativa, tipo


def release_claim(classe: str, entity_id, attempt) -> None:
    """Devolve para a fila uma reivindicacao que nunca chegou ao pool"""
    model, pendente, ativo = CLASSES[classe]
    with SyncSessionLocal() as db:
        db.execute(
            update(model)
            .where(model.id == entity_id, model.attempts == attempt, model.status == ativo)
            .values(status=pendente, started_at=None, heartbeat_at=None, attempts=attempt - 1)
        )
        db.commit()


def claim_order(preferida: str) -> list:
    """Classe preferida primeiro; a outra so quando a preferida estiver vazia"""
    return [preferida, "task" if preferida == "job" else "job"]


def run_maintenance_loop():
    """Loop de manutenção executando rotinas agendadas de saúde e limpeza de disco"""
    logger.info("Maintenance thread iniciada com GC de armazenamento ativo")
    last_reap = 0
    last_cleanup = 0
    last_guest_gc = 0
    last_daily_purge = 0
    
    while not shutdown_requested.wait(5):
        now = time.time()
        
        # 1. Reaper de tarefas travadas a cada 1 min (60s)
        if now - last_reap >= 60:
            try:
                reap_stuck_tasks()
            except Exception as e:
                logger.error(f"Maintenance: erro no Reaper: {e}")
            try:
                retomar_notificacoes_pendentes()
            except Exception as e:
                logger.error(f"Maintenance: erro na retomada de notificacoes: {e}")
            last_reap = now
            
        # 2. Cleanup de sessões analíticas e checagem de saúde de disco a cada 10 min (600s)
        if now - last_cleanup >= 600:
            try:
                run_sessions_cleanup()
                check_storage_health_and_alert()
            except Exception as e:
                logger.error(f"Maintenance: erro no cleanup de sessões / healthcheck: {e}")
            last_cleanup = now

        # 3. Garbage Collector de temporários e pastas guest a cada 30 min (1800s)
        if now - last_guest_gc >= 1800:
            try:
                cleanup_stale_guest_dirs()
            except Exception as e:
                logger.error(f"Maintenance: erro no GC de pastas guest: {e}")
            last_guest_gc = now
            
        # 4. Expurgo diário a cada 24 horas (86400s)
        if now - last_daily_purge >= 86400:
            logger.info("Maintenance: iniciando ciclo diário de expurgo profundo...")
            try:
                run_purge_deleted_accounts()
            except Exception as e:
                logger.error(f"Maintenance: erro no expurgo de contas: {e}")

            try:
                run_purge_old_jobs(days=settings.JOB_RETENTION_DAYS)
            except Exception as e:
                logger.error(f"Maintenance: erro no expurgo de jobs antigos: {e}")

            try:
                run_purge_failed_jobs(days=7)
            except Exception as e:
                logger.error(f"Maintenance: erro no expurgo de jobs com falha: {e}")

            try:
                cleanup_orphan_uploads()
            except Exception as e:
                logger.error(f"Maintenance: erro na limpeza de uploads órfãos: {e}")

            try:
                cleanup_orphan_outputs()
            except Exception as e:
                logger.error(f"Maintenance: erro na limpeza de saidas orfas: {e}")

            try:
                run_purge_expired_records(task_days=settings.JOB_RETENTION_DAYS)
            except Exception as e:
                logger.error(f"Maintenance: erro no expurgo de registros vencidos: {e}")

            last_daily_purge = now

def run_worker():
    concurrency = int(os.getenv("WORKER_CONCURRENCY", "2"))
    logger.info(f"Iniciando worker com concorrência = {concurrency}")
    
    executor = ThreadPoolExecutor(max_workers=concurrency)
    active_tasks = {}  # future -> (type, id, heartbeat_updater)
    preferida = "job"
    
    # Inicia thread de manutenção
    maintenance_thread = threading.Thread(target=run_maintenance_loop, daemon=True)
    maintenance_thread.start()
    
    # Configuração de sinal de término gracioso
    def handle_signal(signum, frame):
        logger.info("Recebido sinal de parada. Encerrando graciosamente...")
        shutdown_requested.set()
        
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    
    while not shutdown_requested.is_set():
        # Limpa tarefas finalizadas do pool de ativas
        done_futures = [f for f, data in active_tasks.items() if f.done()]
        for f in done_futures:
            task_type, entity_id, updater = active_tasks.pop(f)
            updater.stop()
            try:
                f.result()  # raise exceções levantadas se houver
                logger.info(f"Task {task_type}:{entity_id} concluida no pool.")
            except Exception as e:
                logger.error(f"Erro na execucao da task {task_type}:{entity_id}: {e}")
        
        if len(active_tasks) >= concurrency:
            time.sleep(0.5)
            continue

        # Referencias sendo trocadas: nada novo comeca ate o conjunto ficar consistente
        if publicacao_em_andamento():
            time.sleep(1.0)
            continue
            
        # Limit ESM-1v execution to one active task at a time
        skip_task_types = ("esm",) if any(t == "esm" for t, _, _ in active_tasks.values()) else ()

        # Alterna a preferencia entre Jobs e AsyncTasks para nenhuma fila esperar indefinidamente
        task_locked = False
        try:
            with SyncSessionLocal() as db:
                for classe in claim_order(preferida):
                    reivindicado = claim_next(db, classe, skip_task_types=skip_task_types)
                    if reivindicado:
                        break
        except Exception as db_err:
            logger.warning(f"Aguardando banco de dados/tabelas ficarem disponíveis: {db_err}")
            time.sleep(2.0)
            continue

        if reivindicado:
            entity_id, attempt, tipo = reivindicado
            model, _, ativo = CLASSES[classe]
            logger.info(f"Bloqueando {tipo} {entity_id} tentativa {attempt} para processamento")
            runner = run_job_by_id if classe == "job" else run_async_task_by_id
            updater = HeartbeatUpdater(model, entity_id, attempt, ativo)
            try:
                updater.start()
                future = executor.submit(runner, str(entity_id), attempt)
            except Exception as submit_err:
                # Sem Future nao ha quem execute nem quem pare o heartbeat
                logger.error(f"Falha ao submeter {tipo} {entity_id}: {submit_err}")
                updater.stop()
                try:
                    release_claim(classe, entity_id, attempt)
                except Exception as rel_err:
                    logger.error(f"Falha ao devolver {tipo} {entity_id} para a fila: {rel_err}")
                time.sleep(1.0)
                continue
            active_tasks[future] = (tipo, entity_id, updater)
            preferida = "task" if classe == "job" else "job"
            task_locked = True

        if not task_locked:
            time.sleep(1.0)
            
    # Shutdown gracioso
    logger.info("Aguardando tarefas ativas finalizarem...")
    executor.shutdown(wait=True)
    for f, (task_type, entity_id, updater) in active_tasks.items():
        updater.stop()
    logger.info("Worker desligado com sucesso.")

if __name__ == "__main__":
    run_worker()
