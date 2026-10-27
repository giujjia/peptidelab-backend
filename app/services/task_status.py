"""Atualizacao de AsyncTask usada pelos servicos de analise no worker"""
import json
import logging

from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_attempt import e_dona

logger = logging.getLogger(__name__)

# Chaves gravadas dentro de result_metadata em vez de colunas
CHAVES_METADATA = ("nova_aba",)


def atualizar_task(task_id: str, session_factory=None, **kwargs):
    """Atualiza campos da task; chaves de metadata sao mescladas sem apagar metricas e notificacao"""
    with (session_factory or SyncSessionLocal)() as db:
        task = db.get(AsyncTask, task_id)
        if task and not e_dona(task):
            # Tentativa que perdeu a posse nao altera o estado da task
            logger.warning(f"Task {task_id}: gravacao de tentativa obsoleta descartada {list(kwargs)}")
            return
        if not task:
            return
        meta_novos = {k: kwargs.pop(k) for k in CHAVES_METADATA if k in kwargs}
        if meta_novos:
            try:
                meta = json.loads(task.result_metadata) if task.result_metadata else {}
            except ValueError:
                meta = {}
            meta.update(meta_novos)
            task.result_metadata = json.dumps(meta)
        for key, val in kwargs.items():
            if hasattr(task, key):
                setattr(task, key, val)
        db.commit()
