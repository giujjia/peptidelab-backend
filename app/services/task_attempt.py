"""Posse da tentativa em execucao de uma AsyncTask no worker

O worker registra na thread qual tentativa ela executa. Gravacoes de status e
de abas feitas por uma tentativa que perdeu a posse (reaper, cancelamento ou
nova tentativa) sao descartadas. Fora do worker nada muda
"""
import logging
import threading
from contextlib import contextmanager
from typing import Optional

logger = logging.getLogger(__name__)

_local = threading.local()


class TentativaObsoleta(Exception):
    """A thread nao e mais dona da tarefa que executa"""


def definir_tentativa(task_id: str, attempt: int) -> None:
    _local.task_id = str(task_id)
    _local.attempt = attempt


def limpar_tentativa() -> None:
    _local.task_id = None
    _local.attempt = None


def tentativa_atual() -> Optional[tuple]:
    task_id = getattr(_local, "task_id", None)
    if task_id is None:
        return None
    return task_id, _local.attempt


def e_dona(task) -> bool:
    """Linha AsyncTask ainda pertence a tentativa desta thread"""
    atual = tentativa_atual()
    if atual is None or str(task.id) != atual[0]:
        return True
    return task.attempts == atual[1] and task.status == "running"


def verificar_posse() -> None:
    """Levanta TentativaObsoleta se a tentativa desta thread perdeu a posse"""
    atual = tentativa_atual()
    if atual is None:
        return
    from app.core.sync_database import SyncSessionLocal
    from app.models.async_task import AsyncTask
    with SyncSessionLocal() as db:
        task = db.get(AsyncTask, atual[0])
        if task is None or not e_dona(task):
            raise TentativaObsoleta(f"Tentativa {atual[1]} da task {atual[0]} perdeu a posse")


@contextmanager
def posse_exclusiva():
    """Mantem a linha da task travada enquanto o bloco grava resultados

    Cancelamento e nova tentativa alteram essa linha, entao esperam a gravacao terminar;
    se a posse ja foi perdida, levanta TentativaObsoleta antes de gravar
    """
    atual = tentativa_atual()
    if atual is None:
        yield
        return
    from sqlalchemy import select
    from app.core.sync_database import SyncSessionLocal
    from app.models.async_task import AsyncTask
    with SyncSessionLocal() as db:
        consulta = select(AsyncTask).where(AsyncTask.id == atual[0])
        if db.bind.dialect.name != "sqlite":
            consulta = consulta.with_for_update()
        task = db.execute(consulta).scalar_one_or_none()
        if task is None or not e_dona(task):
            db.rollback()
            raise TentativaObsoleta(f"Tentativa {atual[1]} da task {atual[0]} perdeu a posse")
        try:
            yield
        finally:
            # Sem alteracoes na linha; encerrar a transacao solta a trava
            db.rollback()
