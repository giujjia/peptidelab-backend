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
            detail=f"Upload at most {settings.ANALYSIS_MAX_FILES} files at once",
        )


def _tamanho_descompactado_xlsx(path: str) -> int:
    limit = settings.ANALYSIS_MAX_XLSX_UNCOMPRESSED
    total = 0
    with zipfile.ZipFile(path) as zf:
        for info in zf.infolist():
            with zf.open(info) as member:
                while True:
                    chunk = member.read(65536)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > limit:
                        return total
    return total


def _ler(ext: str, path: str) -> Dict[str, pd.DataFrame]:
    if ext == ".csv":
        return {"": pd.read_csv(path)}
    if ext == ".xlsx":
        try:
            tamanho = _tamanho_descompactado_xlsx(path)
        except zipfile.BadZipFile:
            raise HTTPException(status_code=400, detail="Invalid .xlsx file")
        if tamanho > settings.ANALYSIS_MAX_XLSX_UNCOMPRESSED:
            raise HTTPException(status_code=413, detail="Spreadsheet is too large after decompression")
    return pd.read_excel(path, sheet_name=None)


async def ler_planilha(ext: str, path: str) -> Dict[str, pd.DataFrame]:
    """Le CSV ou Excel fora do event loop; CSV retorna uma unica entrada com chave vazia"""
    return await run_in_threadpool(_ler, ext, path)


def validar_volume(sheets: Dict[str, pd.DataFrame]) -> None:
    """Rejeita conjunto de abas acima do limite de linhas ou celulas"""
    validate_totals(sum(len(df) for df in sheets.values()), sum(df.size for df in sheets.values()))


def validate_totals(rows: int, cells: int) -> None:
    if rows > settings.ANALYSIS_MAX_ROWS or cells > settings.ANALYSIS_MAX_CELLS:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Data exceeds limit ({rows} rows, {cells} cells). "
                f"Maximum: {settings.ANALYSIS_MAX_ROWS} rows and {settings.ANALYSIS_MAX_CELLS} cells"
            ),
        )


async def verificar_tarefas_ativas(db, user_id: Optional[str], session_id: str, task_type: Optional[str] = None) -> None:
    """Limita tarefas pending ou running por usuario, por sessao de visitante e no total"""
    from app.models.async_task import AsyncTask

    ativas = AsyncTask.status.in_(("pending", "running"))
    total = (await db.execute(select(func.count()).select_from(AsyncTask).where(ativas))).scalar_one()
    if total >= settings.TASKS_MAX_ACTIVE_GLOBAL:
        raise HTTPException(status_code=503, detail="Server busy. Please try again in a few minutes.")

    if task_type == "esm":
        esm_global = (await db.execute(
            select(func.count()).select_from(AsyncTask).where(ativas, AsyncTask.task_type == "esm")
        )).scalar_one()
        if esm_global >= settings.ESM_MAX_ACTIVE_GLOBAL:
            raise HTTPException(
                status_code=503,
                detail="ESM-1v queue is full. Please try again in a few minutes.",
            )
        if user_id:
            esm_user = (await db.execute(
                select(func.count()).select_from(AsyncTask).where(
                    ativas, AsyncTask.task_type == "esm", AsyncTask.user_id == user_id
                )
            )).scalar_one()
            if esm_user >= settings.ESM_MAX_ACTIVE_USER:
                raise HTTPException(
                    status_code=429,
                    detail="You already have an ESM-1v task in progress. Wait for completion or cancel it before starting another.",
                )

    if user_id:
        filtro, limite = AsyncTask.user_id == user_id, settings.TASKS_MAX_ACTIVE_USER
    else:
        guest_total = (await db.execute(
            select(func.count()).select_from(AsyncTask).where(ativas, AsyncTask.user_id.is_(None))
        )).scalar_one()
        if guest_total >= settings.TASKS_MAX_ACTIVE_GUEST_GLOBAL:
            raise HTTPException(status_code=503, detail="Guest task queue is full. Please sign in or try again later.")
        filtro = (AsyncTask.session_id == session_id) & AsyncTask.user_id.is_(None)
        limite = settings.TASKS_MAX_ACTIVE_GUEST_SESSION
    proprias = (await db.execute(select(func.count()).select_from(AsyncTask).where(ativas, filtro))).scalar_one()
    if proprias >= limite:
        raise HTTPException(
            status_code=429,
            detail=f"Limit of {limite} running task(s) reached. Wait for completion or cancel a task.",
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
async def vaga_de_tarefa(db, user_id: Optional[str], session_id: str, task_type: Optional[str] = None):
    """Reserva a vaga: limites conferidos e tarefa criada dentro do mesmo bloco

    A trava so solta no commit que grava a nova tarefa, entao duas submissoes
    simultaneas nao passam pela mesma contagem e a exclusao da sessao espera
    """
    from app.services.analysis_session import sessao_existe

    async with trava_de_tarefas(db):
        # A sessao pode ter sido excluida entre a leitura da rota e a trava
        if not sessao_existe(session_id):
            raise HTTPException(status_code=404, detail="Session not found")
        await verificar_tarefas_ativas(db, user_id, session_id, task_type=task_type)
        yield
