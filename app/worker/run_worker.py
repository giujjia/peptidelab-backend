import sys
import os
import time
import logging
import signal
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

# Garante importação correta do diretório app
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from app.core.config import settings
from app.core.sync_database import SyncSessionLocal
from app.models.job import Job, JobStatus
from app.models.async_task import AsyncTask
from app.worker.job_runner import run_job_by_id, run_async_task_by_id
from app.worker.maintenance import reap_stuck_tasks, run_sessions_cleanup, run_purge_deleted_accounts

# Configuração de Logs
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("peptidelab-worker")

shutdown_requested = threading.Event()

class HeartbeatUpdater:
    def __init__(self, model_class, entity_id, interval=15):
        self.model_class = model_class
        self.entity_id = entity_id
        self.interval = interval
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)
        
    def start(self):
        self.thread.start()
        
    def stop(self):
        self.stop_event.set()
        self.thread.join(timeout=2)
        
    def _run(self):
        while not self.stop_event.wait(self.interval):
            try:
                with SyncSessionLocal() as db:
                    entity = db.get(self.model_class, self.entity_id)
                    if entity:
                        entity.heartbeat_at = datetime.now(timezone.utc)
                        db.commit()
            except Exception as e:
                logger.debug(f"Heartbeat error for {self.entity_id}: {e}")

def run_maintenance_loop():
    """Loop de manutenção executando rotinas agendadas"""
    logger.info("Maintenance thread iniciada")
    last_reap = 0
    last_cleanup = 0
    last_purge = 0
    
    while not shutdown_requested.wait(5):
        now = time.time()
        
        # Reaper a cada 1 min
        if now - last_reap >= 60:
            try:
                reap_stuck_tasks()
            except Exception as e:
                logger.error(f"Maintenance: erro no Reaper: {e}")
            last_reap = now
            
        # Cleanup de sessoes a cada 10 min
        if now - last_cleanup >= 600:
            run_sessions_cleanup()
            last_cleanup = now
            
        # Purge de contas deletadas a cada 24 horas (86400s)
        if now - last_purge >= 86400:
            try:
                run_purge_deleted_accounts()
            except Exception as e:
                logger.error(f"Maintenance: erro no expurgo de contas: {e}")
            last_purge = now

def run_worker():
    concurrency = int(os.getenv("WORKER_CONCURRENCY", "2"))
    logger.info(f"Iniciando worker com concorrência = {concurrency}")
    
    executor = ThreadPoolExecutor(max_workers=concurrency)
    active_tasks = {}  # future -> (type, id, heartbeat_updater)
    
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
            
        # Busca e tenta travar um Job PENDING
        task_locked = False
        with SyncSessionLocal() as db:
            is_sqlite = db.bind.dialect.name == "sqlite"
            
            # 1. Tentar obter Job pendente
            if is_sqlite:
                job = db.query(Job).filter(Job.status == JobStatus.PENDING).order_by(Job.created_at.asc()).first()
            else:
                job = db.query(Job).filter(Job.status == JobStatus.PENDING).order_by(Job.created_at.asc()).with_for_update(skip_locked=True).limit(1).first()
                
            if job:
                logger.info(f"Bloqueando Job {job.id} para processamento")
                job.status = JobStatus.PROCESSING
                job.started_at = datetime.now(timezone.utc)
                job.heartbeat_at = datetime.now(timezone.utc)
                job.attempts += 1
                db.commit()
                
                # Inicia updater de heartbeat
                updater = HeartbeatUpdater(Job, job.id)
                updater.start()
                
                # Submete ao thread pool
                future = executor.submit(run_job_by_id, str(job.id))
                active_tasks[future] = ("job", job.id, updater)
                task_locked = True
                
            # 2. Se não achou Job, tenta obter AsyncTask
            if not task_locked:
                if is_sqlite:
                    task = db.query(AsyncTask).filter(AsyncTask.status == "pending").order_by(AsyncTask.created_at.asc()).first()
                else:
                    task = db.query(AsyncTask).filter(AsyncTask.status == "pending").order_by(AsyncTask.created_at.asc()).with_for_update(skip_locked=True).limit(1).first()
                    
                if task:
                    logger.info(f"Bloqueando AsyncTask {task.id} (tipo: {task.task_type}) para processamento")
                    task.status = "running"
                    task.started_at = datetime.now(timezone.utc)
                    task.heartbeat_at = datetime.now(timezone.utc)
                    task.attempts += 1
                    db.commit()
                    
                    updater = HeartbeatUpdater(AsyncTask, task.id)
                    updater.start()
                    
                    future = executor.submit(run_async_task_by_id, str(task.id))
                    active_tasks[future] = (task.task_type, task.id, updater)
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
