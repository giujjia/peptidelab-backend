"""Limites de custo das rotas publicas da Analysis Tool"""
import asyncio
import contextlib
import weakref
import zipfile
from typing import Dict, List, Optional

import pandas as pd
from fastapi import HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from sqlalchemy import func, select, text

from app.core.config import settings


def validar_quantidade_arquivos(files: List[UploadFile]) -> None:
    if len(files) > settings.ANALYSIS_MAX_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"Envie no maximo {settings.ANALYSIS_MAX_FILES} arquivos por vez",
        )


def _tamanho_descompactado_xlsx(path: str) -> int:
    with zipfile.ZipFile(path) as zf:
        return sum(info.file_size for info in zf.infolist())


def _ler(ext: str, path: str) -> Dict[str, pd.DataFrame]:
    if ext == ".csv":
        return {"": pd.read_csv(path)}
    if ext == ".xlsx":
        try:
            tamanho = _tamanho_descompactado_xlsx(path)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Arquivo .xlsx invalido")
        if tamanho > settings.ANALYSIS_MAX_XLSX_UNCOMPRESSED:
            raise HTTPException(status_code=413, detail="Planilha muito grande depois de descompactada")
    return pd.read_excel(path, sheet_name=None)


async def ler_planilha(ext: str, path: str) -> Dict[str, pd.DataFrame]:
    """Le CSV ou Excel fora do event loop; CSV retorna uma unica entrada com chave vazia"""
    return await run_in_threadpool(_ler, ext, path)


def validar_volume(sheets: Dict[str, pd.DataFrame]) -> None:
    """Rejeita conjunto de abas acima do limite de linhas ou celulas"""
    linhas = sum(len(df) for df in sheets.values())
    celulas = sum(df.size for df in sheets.values())
    if linhas > settings.ANALYSIS_MAX_ROWS or celulas > settings.ANALYSIS_MAX_CELLS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Dados acima do limite ({linhas} linhas, {celulas} celulas). "
                f"Maximo: {settings.ANALYSIS_MAX_ROWS} linhas e {settings.ANALYSIS_MAX_CELLS} celulas"
            ),
        )


async def verificar_tarefas_ativas(db, user_id: Optional[str], session_id: str) -> None:
    """Limita tarefas pending ou running por usuario, por sessao de visitante e no total"""
    from app.models.async_task import AsyncTask

    ativas = AsyncTask.status.in_(("pending", "running"))
    total = (await db.execute(select(func.count()).select_from(AsyncTask).where(ativas))).scalar_one()
    if total >= settings.TASKS_MAX_ACTIVE_GLOBAL:
        raise HTTPException(status_code=503, detail="Servidor ocupado. Tente novamente em alguns minutos.")

    if user_id:
        filtro, limite = AsyncTask.user_id == user_id, settings.TASKS_MAX_ACTIVE_USER
    else:
        filtro = (AsyncTask.session_id == session_id) & AsyncTask.user_id.is_(None)
        limite = settings.TASKS_MAX_ACTIVE_GUEST_SESSION
    proprias = (await db.execute(select(func.count()).select_from(AsyncTask).where(ativas, filtro))).scalar_one()
    if proprias >= limite:
        raise HTTPException(
            status_code=429,
            detail=f"Limite de {limite} tarefa(s) em andamento atingido. Aguarde a conclusao ou cancele uma tarefa.",
        )


# Serializa contagem e criacao de tarefas neste processo; no PostgreSQL a trava consultiva vale entre processos
_travas_por_loop: "weakref.WeakKeyDictionary" = weakref.WeakKeyDictionary()
TRAVA_TAREFAS = "peptidelab_async_task_quota"


def _trava_local() -> asyncio.Lock:
    # asyncio.Lock pertence a um event loop; cada loop tem a sua
    loop = asyncio.get_running_loop()
    trava = _travas_por_loop.get(loop)
    if trava is None:
        trava = _travas_por_loop[loop] = asyncio.Lock()
    return trava


@contextlib.asynccontextmanager
async def trava_de_tarefas(db):
    """Trava da criacao de tarefas; a consultiva do PostgreSQL so solta no fim da transacao"""
    async with _trava_local():
        if db.bind.dialect.name == "postgresql":
            await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:chave))"), {"chave": TRAVA_TAREFAS})
        try:
            yield
        except BaseException:
            await db.rollback()
            raise


@contextlib.asynccontextmanager
async def vaga_de_tarefa(db, user_id: Optional[str], session_id: str):
    """Reserva a vaga: limites conferidos e tarefa criada dentro do mesmo bloco

    A trava so solta no commit que grava a nova tarefa, entao duas submissoes
    simultaneas nao passam pela mesma contagem e a exclusao da sessao espera
    """
    from app.services.analysis_session import sessao_existe

    async with trava_de_tarefas(db):
        # A sessao pode ter sido excluida entre a leitura da rota e a trava
        if not sessao_existe(session_id):
            raise HTTPException(status_code=404, detail="Sessao nao encontrada")
        await verificar_tarefas_ativas(db, user_id, session_id)
        yield
