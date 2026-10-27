"""Atualizacao de AsyncTask usada pelos servicos de analise no worker

A posse e verificada na propria instrucao UPDATE: na thread do worker a linha precisa ter
o mesmo numero de tentativa e status running; fora dele, uma task cancelada nunca muda.
Metadata e mesclado por compare-and-set sobre o texto lido
"""
import json
import logging
from typing import Optional

from sqlalchemy import update

from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_attempt import e_dona, tentativa_atual

logger = logging.getLogger(__name__)

# Chaves gravadas dentro de result_metadata em vez de colunas
CHAVES_METADATA = ("nova_aba", "metrics")
TENTATIVAS_CAS = 3


def condicoes_de_posse(task_id: str) -> list:
    """Condicoes que a linha precisa atender no momento da gravacao"""
    condicoes = [AsyncTask.id == task_id]
    atual = tentativa_atual()
    if atual is not None and atual[0] == str(task_id):
        condicoes += [AsyncTask.attempts == atual[1], AsyncTask.status == "running"]
    else:
        condicoes.append(AsyncTask.status != "cancelled")
    return condicoes


def _mesclar(texto: Optional[str], novos: dict) -> str:
    try:
        meta = json.loads(texto) if texto else {}
    except ValueError:
        meta = {}
    meta.update(novos)
    return json.dumps(meta)


def atualizar_task(task_id: str, session_factory=None, **kwargs) -> bool:
    """Atualiza campos da task e mescla chaves de metadata; devolve True se a linha mudou"""
    meta_novos = {k: kwargs.pop(k) for k in CHAVES_METADATA if k in kwargs}
    valores = {k: v for k, v in kwargs.items() if hasattr(AsyncTask, k)}
    if not valores and not meta_novos:
        return False
    for _ in range(TENTATIVAS_CAS):
        with (session_factory or SyncSessionLocal)() as db:
            task = db.get(AsyncTask, task_id)
            if task is None:
                return False
            if not e_dona(task):
                # Atalho: tentativa que ja perdeu a posse nem tenta gravar
                logger.warning(f"Task {task_id}: gravacao de tentativa obsoleta descartada {list(kwargs) + list(meta_novos)}")
                return False
            condicoes = condicoes_de_posse(task_id)
            dados = dict(valores)
            if meta_novos:
                texto = task.result_metadata
                dados["result_metadata"] = _mesclar(texto, meta_novos)
                condicoes.append(AsyncTask.result_metadata == texto if texto is not None
                                 else AsyncTask.result_metadata.is_(None))
            res = db.execute(update(AsyncTask).where(*condicoes).values(**dados))
            db.commit()
            if res.rowcount == 1:
                return True
        if not meta_novos:
            break
        # Metadata mudou entre a leitura e a gravacao; relê e tenta de novo se ainda for dona
    logger.warning(f"Task {task_id}: gravacao recusada, posse perdida ou status final ja definido")
    return False
