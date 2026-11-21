import time
import tempfile

import openpyxl
from openpyxl.cell import WriteOnlyCell
import regex
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
import os
import uuid
import logging
import pandas as pd
from typing import Dict, List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, Depends, UploadFile, File, Form, HTTPException, Query
from fastapi.responses import FileResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from sqlalchemy import update as sa_update

from app.auth.security import get_current_user_id, get_optional_user_id
from app.core.config import settings
from app.core.database import get_db
from app.services.analysis_session import (
    criar_sessao, obter_sessao, remover_sessao, sessoes_com_tarefa_ativa
)
from app.services.session_store import SheetVersionConflict
from app.services.gene_lookup import lookup_gene_symbols_batch, GeneReferenceUnavailable
from app.services.compare_service import mapear_multiplas_origens
from app.core.rate_limiter import rate_limiter
from app.services.analysis_limits import (
    ler_planilha, validar_quantidade_arquivos, validar_volume, validate_totals, vaga_de_tarefa, trava_de_tarefas
)

logger = logging.getLogger(__name__)

# Limites por IP: entrada de dados, edicoes sincronas e criacao de tarefas
LIMITE_ENTRADA = [Depends(rate_limiter(limite=10, janela=60))]
LIMITE_EDICAO = [Depends(rate_limiter(limite=30, janela=60))]
LIMITE_TAREFA = [Depends(rate_limiter(limite=10, janela=60))]
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
# Formatos que o servidor consegue ler; .xls exigiria xlrd, que nao esta instalado
ANALYSIS_EXTENSIONS = (".xlsx", ".csv")

EXAMPLE_DATA_PATH = os.path.join(PROJECT_ROOT, "app", "static", "examples", "analysis_example.xlsx")
COMPARE_EXAMPLE_A_PATH = os.path.join(PROJECT_ROOT, "app", "static", "examples", "compare_example_a.xlsx")
COMPARE_EXAMPLE_B_PATH = os.path.join(PROJECT_ROOT, "app", "static", "examples", "compare_example_b.xlsx")

router = APIRouter()

async def _read_uploaded_sheets(
    files: List[UploadFile],
    existing_names: set,
    existing_rows: int = 0,
    existing_cells: int = 0,
    always_prefix: bool = False,
) -> Dict[str, pd.DataFrame]:
    from app.services.storage import save_upload_file, MAX_ANALYSIS_FILE_SIZE

    sheets: Dict[str, pd.DataFrame] = {}
    used_names = {n.lower() for n in existing_names}
    total_rows = existing_rows
    total_cells = existing_cells

    def unique_name(name: str) -> str:
        final, counter = name, 1
        while final.lower() in used_names:
            final = f"{name}_{counter}"
            counter += 1
        used_names.add(final.lower())
        return final

    for file in files:
        if not file.filename:
            continue
        safe_filename = os.path.basename(file.filename)
        ext = os.path.splitext(safe_filename)[1].lower()
        if ext not in ANALYSIS_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Unsupported format ({safe_filename}). Use .xlsx or .csv")

        base_name = os.path.splitext(safe_filename)[0].lower()
        if always_prefix:
            base_name = base_name.replace(" ", "_")

        try:
            temp_path = await save_upload_file(
                file,
                category="analysis",
                allowed_extensions=set(ANALYSIS_EXTENSIONS),
                max_size=MAX_ANALYSIS_FILE_SIZE,
            )
        except ValueError as val_err:
            raise HTTPException(status_code=400, detail=str(val_err))

        try:
            lidas = await ler_planilha(ext, temp_path)
            if ext == ".csv":
                raw_name = f"{base_name}_data" if (always_prefix or len(files) > 1) else "data"
                parsed = [(raw_name, lidas[""])]
            else:
                parsed = [
                    (f"{base_name}_{name.lower()}" if (always_prefix or len(files) > 1) else name.lower(), df)
                    for name, df in lidas.items()
                ]
            for raw_name, df in parsed:
                total_rows += len(df)
                total_cells += df.size
                validate_totals(total_rows, total_cells)
                sheets[unique_name(raw_name)] = df
        except HTTPException:
            raise
        except Exception as e:
            logger.warning(f"Erro ao ler arquivo enviado {safe_filename}: {e}", exc_info=True)
            raise HTTPException(status_code=400, detail=f"Error processing {safe_filename}: invalid or unreadable spreadsheet")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    return sheets


@router.post("/upload", dependencies=LIMITE_ENTRADA)
async def upload_analysis_file(
    files: List[UploadFile] = File(...),
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Recebe Excel ou CSV, valida sheets, cria sessão (guest ou autenticada) e retorna sugestões"""
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")
    validar_quantidade_arquivos(files)

    try:
        sheets = await _read_uploaded_sheets(files, existing_names=set())
        if not sheets:
            raise HTTPException(status_code=400, detail="No sheets found in the uploaded files")

        uid_str = str(user_id) if user_id else None
        # Gravacao das abas no SQLite fora do event loop
        return await run_in_threadpool(_new_session, sheets, uid_str)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro no upload: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


def _new_session(sheets: Dict[str, pd.DataFrame], uid_str: Optional[str]) -> dict:
    """Cria a sessao com as abas e devolve a resposta de upload e dos exemplos"""
    session = criar_sessao(sheets, uid_str)
    return {
        "session_id": session.session_id,
        "sheets": {name: {"columns": df.columns.tolist(), "row_count": len(df)} for name, df in sheets.items()},
    }


@router.get("/sheet/{session_id}/{sheet_name}")
def get_sheet_data(
    session_id: str,
    sheet_name: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=200),
    search: Optional[str] = Query(None),
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Retorna dados paginados e filtrados de uma sheet"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{sheet_name}' not found")

    return session.get_sheet_data(sheet_name.lower(), page, page_size, search=search)


class ToggleColumnsRequest(BaseModel):
    session_id: str
    sheet_name: str
    hidden_columns: List[str]
    # Pagina e busca da tela, para a resposta nao trocar a tabela filtrada pela aba inteira
    page: int = Field(1, ge=1)
    search: Optional[str] = None

@router.post("/toggle-columns")
def toggle_columns(
    req: ToggleColumnsRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Atualiza colunas visiveis de uma sheet"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    sheet_key = req.sheet_name.lower()
    if sheet_key not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    hidden = session.hidden_columns
    hidden[sheet_key] = req.hidden_columns
    session.hidden_columns = hidden
    data = session.get_sheet_data(sheet_key, req.page, search=req.search)

    return {"success": True, "data": data}


def _safe_excel_cell(ws, value):
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    if isinstance(value, str) and value.startswith("="):
        cell = WriteOnlyCell(ws, value=value)
        cell.data_type = "s"
        return cell
    return value


def _remove_temp_file(path: str) -> None:
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


_CARACTERES_PROIBIDOS_EXCEL = regex.compile(r"[:\\/?*\[\]]")


def _nome_aba_excel(nome: str, usados: set) -> str:
    """Nome aceito pelo Excel (sem : \\ / ? * [ ], ate 31 caracteres) e unico sem diferenciar caixa"""
    base = _CARACTERES_PROIBIDOS_EXCEL.sub("_", nome).strip("'") or "sheet"
    if base.lower() == "history":
        base = f"{base}_"
    candidato, contador = base[:31], 1
    while candidato.lower() in usados:
        sufixo = f"_{contador}"
        candidato = base[:31 - len(sufixo)] + sufixo
        contador += 1
    usados.add(candidato.lower())
    return candidato


@router.get("/download/{session_id}", dependencies=LIMITE_EDICAO)
def download_excel(
    session_id: str,
    search: Optional[str] = Query(None),
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Gera Excel com dados atuais e filtrados e retorna para download"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    wb = openpyxl.Workbook(write_only=True)
    usados = set()
    for sheet_name in session.sheets.keys():
        df = session.sheets[sheet_name]
        # toggle-columns grava as ocultas pelo nome em minusculas
        hidden = session.hidden_columns.get(sheet_name.lower(), [])
        visible_cols = [c for c in df.columns if c not in hidden]
        df_export = df[visible_cols]

        if search and visible_cols:
            # Texto literal, como a busca da tela; nunca interpretado como regex
            mask = df_export.astype(str).apply(
                lambda row: row.str.contains(search, case=False, na=False, regex=False)
            ).any(axis=1)
            df_export = df_export[mask]

        nome_excel = _nome_aba_excel(sheet_name, usados)
        ws = wb.create_sheet(title=nome_excel)
        ws.append([_safe_excel_cell(ws, col) for col in df_export.columns])
        for row in df_export.itertuples(index=False, name=None):
            ws.append([_safe_excel_cell(ws, val) for val in row])

    if not wb.sheetnames:
        wb.create_sheet(title="sheet")

    fd, tmp_path = tempfile.mkstemp(prefix="peptidelab_export_", suffix=".xlsx")
    os.close(fd)
    try:
        wb.save(tmp_path)
    except Exception:
        _remove_temp_file(tmp_path)
        raise

    return FileResponse(
        tmp_path,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        filename=f"analysis_{session_id[:8]}.xlsx",
        background=BackgroundTask(_remove_temp_file, tmp_path),
    )


@router.post("/load-example", dependencies=LIMITE_ENTRADA)
def load_example_data(
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Carrega dataset de exemplo estático (disponível para convidados e logados)"""
    if not os.path.exists(EXAMPLE_DATA_PATH):
        raise HTTPException(status_code=404, detail="Example file not found")

    try:
        sheets_raw = pd.read_excel(EXAMPLE_DATA_PATH, sheet_name=None)
        sheets = {name.lower(): df for name, df in sheets_raw.items()}
        return _new_session(sheets, str(user_id) if user_id else None)
    except Exception as e:
        logger.error(f"Erro ao carregar exemplo: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


@router.post("/load-compare-example", dependencies=LIMITE_ENTRADA)
def load_compare_example_data(
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Carrega os datasets pareados de comparacao do artigo (Rodada 1 vs Rodada 2)"""
    if not os.path.exists(COMPARE_EXAMPLE_A_PATH) or not os.path.exists(COMPARE_EXAMPLE_B_PATH):
        raise HTTPException(status_code=404, detail="Comparison example files not found")

    try:
        sheets_a = pd.read_excel(COMPARE_EXAMPLE_A_PATH, sheet_name=None)
        sheets_b = pd.read_excel(COMPARE_EXAMPLE_B_PATH, sheet_name=None)

        sheets = {}
        for name, df in sheets_a.items():
            sheets[f"r1_{name.lower()}"] = df
        for name, df in sheets_b.items():
            sheets[f"r2_{name.lower()}"] = df
        return _new_session(sheets, str(user_id) if user_id else None)
    except Exception as e:
        logger.error(f"Erro ao carregar exemplo de comparacao: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


@router.post("/import-files", dependencies=LIMITE_ENTRADA)
async def import_files_to_session(
    session_id: str = Form(...),
    files: List[UploadFile] = File(...),
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Importa novos arquivos Excel/CSV para dentro de uma sessao ja existente"""
    if not files:
        raise HTTPException(status_code=400, detail="No files uploaded")
    validar_quantidade_arquivos(files)

    uid_str = str(user_id) if user_id else None
    session = obter_sessao(session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    try:
        existing_names = set(session.sheets.keys())
        existing_summaries = [session.sheet_summary(name) for name in existing_names]
        existing_rows = sum(r["row_count"] for r in existing_summaries if r)
        existing_cells = sum(r["row_count"] * len(r["columns"]) for r in existing_summaries if r)

        new_sheets = await _read_uploaded_sheets(
            files,
            existing_names=existing_names,
            existing_rows=existing_rows,
            existing_cells=existing_cells,
            always_prefix=True,
        )
        if not new_sheets:
            raise HTTPException(status_code=400, detail="No valid sheets found in the uploaded files")
        return await run_in_threadpool(_save_import, session, new_sheets)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao importar arquivos para sessao {session_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


def _save_import(session, new_sheets: Dict[str, pd.DataFrame]) -> dict:
    """Confere o limite da sessao inteira, grava as abas novas e devolve o catalogo atualizado"""
    existing = [session.sheet_summary(name) for name in session.sheets.keys()]
    rows = sum(r["row_count"] for r in existing if r) + sum(len(df) for df in new_sheets.values())
    cells = sum(r["row_count"] * len(r["columns"]) for r in existing if r) + sum(df.size for df in new_sheets.values())
    validate_totals(rows, cells)

    for name, df in new_sheets.items():
        session.sheets[name] = df

    catalog = {name: session.sheet_summary(name) for name in session.sheets.keys()}
    return {
        "session_id": session.session_id,
        "sheets": {name: info for name, info in catalog.items() if info},
        "new_sheets": list(new_sheets.keys()),
        "message": f"{len(new_sheets)} new sheet(s) imported successfully!",
    }


# Rotas de integracao com Jobs e tarefas da sessao (autenticacao opcional ou estrita conforme a rota)

@router.get("/jobs")
async def listar_jobs_disponiveis(
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Lista Jobs COMPLETED do usuario logado para conexao com a tabela (retorna [] para visitantes)"""
    if not user_id:
        return []

    from app.models.job import Job, JobStatus

    result = await db.execute(
        select(Job)
        .where(Job.user_id == user_id, Job.status == JobStatus.COMPLETED)
        .order_by(Job.created_at.desc())
    )
    jobs = result.scalars().all()

    return [
        {
            "id": str(j.id),
            "mutation_type": j.mutation_type,
            "created_at": j.created_at.isoformat(),
            "has_dbpepmutref": bool(j.output_dbpepmutref_path),
        }
        for j in jobs
    ]


@router.get("/tasks")
async def listar_tasks_usuario(
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db)
):
    """Retorna as tarefas assíncronas (ESM-1v, ID Mapping, Compare) mais recentes do usuário logado"""
    if not user_id:
        return []

    from app.models.async_task import AsyncTask
    from app.services.analysis_session import sessao_disponivel

    uid_str = str(user_id)
    result = await db.execute(
        select(AsyncTask)
        .where(AsyncTask.user_id == uid_str)
        .order_by(AsyncTask.created_at.desc())
        .limit(20)
    )
    tasks = result.scalars().all()

    disponibilidade = {}
    for t in tasks:
        if t.session_id not in disponibilidade:
            disponibilidade[t.session_id] = sessao_disponivel(t.session_id, uid_str)

    return [
        {
            "id": t.id,
            "task_type": t.task_type,
            "session_id": t.session_id,
            "session_available": disponibilidade.get(t.session_id, False),
            "status": t.status,
            "progress": t.progress,
            "total": t.total,
            "error": t.error,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "finished_at": t.finished_at.isoformat() if t.finished_at else None,
        }
        for t in tasks
    ]


def _info_job(job, df) -> dict:
    tipo = job.mutation_type.value if hasattr(job.mutation_type, "value") else str(job.mutation_type)
    return {"mutation_type": tipo, "dbpepmutref_rows": len(df)}


def _resposta_sessao(session, sheets_info: dict) -> dict:
    """Formato unico de sessao aberta: abas com colunas e total, e Job conectado"""
    return {
        "session_id": session.session_id,
        "sheets": sheets_info,
        "connected_job_id": session.connected_job_id,
        "connected_job_info": session.connected_job_info,
        "retain_until": session.retain_until or None,
    }


async def _job_with_relation(db: AsyncSession, job_id: str, user_id: uuid.UUID):
    from app.models.job import Job, JobStatus
    try:
        job_uuid = uuid.UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Job not found")
    result = await db.execute(select(Job).where(Job.id == job_uuid, Job.user_id == user_id))
    job = result.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Job is not completed")
    if not job.output_dbpepmutref_path or not os.path.exists(job.output_dbpepmutref_path):
        raise HTTPException(status_code=404, detail="dbpepmutref results file not found")
    return job


@router.post("/load-job-session/{job_id}")
async def carregar_sessao_de_job(
    job_id: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """Cria uma nova sessão de análise diretamente a partir dos resultados de um Job concluído"""
    job = await _job_with_relation(db, job_id, user_id)

    def create_from_job():
        df = pd.read_csv(job.output_dbpepmutref_path, sep="\t")
        sheets = {f"{_info_job(job, df)['mutation_type']}_peptides": df}
        validar_volume(sheets)
        session = criar_sessao(sheets, str(user_id))
        session.connected_job_id = job_id
        session.connected_job_info = _info_job(job, df)
        session.dbpepmutref = df
        # Mesmo formato do upload e da reabertura
        return _resposta_sessao(session, sheets_info={
            name: {"columns": d.columns.tolist(), "row_count": len(d)} for name, d in sheets.items()
        })

    try:
        return await run_in_threadpool(create_from_job)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro ao carregar sessão a partir do job {job_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")



class ConnectJobRequest(BaseModel):
    session_id: str
    job_id: str

@router.post("/connect-job")
async def conectar_job(
    req: ConnectJobRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db)
):
    """Conecta um Job do usuário logado à sessão, carregando o dbpepmutref"""
    if not user_id:
        raise HTTPException(status_code=401, detail="You must sign in to connect data from a saved Job.")

    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    job = await _job_with_relation(db, req.job_id, user_id)

    def connect():
        df = pd.read_csv(job.output_dbpepmutref_path, sep="\t")
        if session.user_id is None:
            session.user_id = str(user_id)
        session.dbpepmutref = df
        session.connected_job_id = req.job_id
        session.connected_job_info = _info_job(job, df)
        return df

    try:
        df = await run_in_threadpool(connect)

        return {
            "success": True,
            "job_id": req.job_id,
            "mutation_type": job.mutation_type,
            "dbpepmutref_rows": len(df),
            "dbpepmutref_columns": df.columns.tolist(),
        }
    except Exception as e:
        logger.error(f"Erro ao ler dbpepmutref: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


class DisconnectJobRequest(BaseModel):
    session_id: str


@router.post("/disconnect-job")
def desconectar_job(
    req: DisconnectJobRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Desconecta Job da sessao"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    session.connected_job_id = None
    session.connected_job_info = None
    session.dbpepmutref = None
    return {"success": True}


class AddGenesRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str

@router.post("/add-genes", dependencies=LIMITE_EDICAO)
async def add_genes(
    req: AddGenesRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Adiciona a coluna Gene baseada em uma coluna alvo selecionada pelo usuário"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    df = await run_in_threadpool(session.sheets.__getitem__, req.sheet_name.lower())
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.target_column}' not found in sheet")

    try:
        unique_ids = df[req.target_column].dropna().unique()
        mapping = await run_in_threadpool(lookup_gene_symbols_batch, unique_ids)

        gene_col = df[req.target_column].map(mapping).fillna("N/A")
        if 'Gene' in df.columns:
            df['Gene'] = gene_col
        else:
            pos = df.columns.get_loc(req.target_column)
            df.insert(pos + 1, "Gene", gene_col)

        def save():
            session.sheets[req.sheet_name.lower()] = df
            return session.get_sheet_data(req.sheet_name.lower())

        data = await run_in_threadpool(save)
        
        return {
            "success": True, 
            "message": f"Column 'Gene' added based on '{req.target_column}'",
            "data": data
        }
    except GeneReferenceUnavailable as e:
        # Sem referencia a anotacao existente e preservada
        logger.error(f"Referencia de genes indisponivel: {e}")
        raise HTTPException(status_code=503, detail="Gene reference database unavailable")
    except SheetVersionConflict as e:
        raise HTTPException(status_code=409, detail=f"{e}. Reload the sheet and try again")
    except Exception as e:
        logger.error(f"Erro ao adicionar genes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


class AddProteinIdRequest(BaseModel):
    session_id: str
    target_sheet: Optional[str] = None
    sheet_name: Optional[str] = None
    target_sequence_column: Optional[str] = None
    target_column: Optional[str] = None

@router.post("/add-protein-id", dependencies=LIMITE_EDICAO)
def add_protein_id(
    req: AddProteinIdRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Mapeia o Protein ID do banco mutado (dbpepmutref) para a sheet destino usando a Sequencia como chave"""
    target_sheet = req.target_sheet or req.sheet_name
    target_seq_col = req.target_sequence_column or req.target_column
    if not target_sheet or not target_seq_col:
        raise HTTPException(status_code=400, detail="Sheet and target column are required")

    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if session.dbpepmutref is None:
        raise HTTPException(status_code=400, detail="No Job connected. Connect a Job first to load the database.")

    ts_name = target_sheet.lower()
    if ts_name not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Target sheet '{target_sheet}' not found")

    df_target = session.sheets[ts_name]
    df_db = session.dbpepmutref

    if target_seq_col not in df_target.columns:
        raise HTTPException(status_code=400, detail=f"Column '{target_seq_col}' not found in the current table")

    db_cols_lower = {c.lower(): c for c in df_db.columns}
    seq_col_db = None
    for cand in ["peptidesequence", "sequence", "peptide", "seq"]:
        if cand in db_cols_lower:
            seq_col_db = db_cols_lower[cand]
            break
            
    prot_col_db = None
    for cand in ["theproteinlocci", "proteinid", "protein_id", "protein", "locus", "id"]:
        if cand in db_cols_lower:
            prot_col_db = db_cols_lower[cand]
            break

    if not seq_col_db or not prot_col_db:
        raise HTTPException(status_code=400, detail="Could not detect Sequence or Protein columns in the connected database.")

    try:
        mapping = mapear_multiplas_origens(df_db, seq_col_db, prot_col_db)
        protein_col = df_target[target_seq_col].map(mapping)
        col_name = "TheProteinLocci"
        
        if col_name in df_target.columns:
            df_target[col_name] = protein_col
        else:
            pos = df_target.columns.get_loc(target_seq_col)
            df_target.insert(pos + 1, col_name, protein_col)
            
        session.sheets[ts_name] = df_target
        data = session.get_sheet_data(ts_name)
        
        return {
            "success": True, 
            "message": f"Protein IDs retrieved successfully from connected database",
            "data": data
        }
    except SheetVersionConflict as e:
        raise HTTPException(status_code=409, detail=f"{e}. Reload the sheet and try again")
    except Exception as e:
        logger.error(f"Erro ao adicionar protein ID: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


class RemoveContaminantsRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str
    # Expressao regular, sem diferenciar maiusculas
    keyword: str = "contaminant"
    # Sem persistir: so conta e mostra exemplos do que seria removido
    dry_run: bool = False
    # Versao da aba mostrada na previa; a remocao e recusada se a aba mudou depois
    expected_version: Optional[int] = None


MAX_PATTERN_LENGTH = 200
AMOSTRA_REMOCAO = 5


# Prazos da regex do usuario: por celula e para a coluna inteira
REGEX_TEMPO_CELULA = 0.1
REGEX_TEMPO_TOTAL = 10.0


class RegexLenta(Exception):
    """Avaliacao da expressao passou do prazo"""


def _compilar_padrao(padrao: str):
    if not padrao or len(padrao) > MAX_PATTERN_LENGTH:
        raise HTTPException(status_code=400, detail=f"Pattern must have 1 to {MAX_PATTERN_LENGTH} characters")
    try:
        # Pacote regex aceita timeout na busca; o re da biblioteca padrao nao
        return regex.compile(padrao, regex.IGNORECASE)
    except regex.error as e:
        raise HTTPException(status_code=400, detail=f"Invalid regular expression: {e}")


def _linhas_que_casam(valores: pd.Series, padrao) -> pd.Series:
    """Mascara das celulas que casam com o padrao, com prazo por celula e prazo total"""
    prazo_final = time.monotonic() + REGEX_TEMPO_TOTAL
    resultado = []
    for valor in valores.astype(str):
        restante = prazo_final - time.monotonic()
        if restante <= 0:
            raise RegexLenta()
        try:
            resultado.append(padrao.search(valor, timeout=min(REGEX_TEMPO_CELULA, restante)) is not None)
        except TimeoutError:
            raise RegexLenta()
    return pd.Series(resultado, index=valores.index, dtype=bool)


def _previa_remocao(df: pd.DataFrame, removidas, coluna: str, versao: Optional[int]) -> dict:
    valores = df.loc[removidas, coluna].astype(str).head(AMOSTRA_REMOCAO).tolist()
    return {"dry_run": True, "removed_count": int(removidas.sum()), "remaining_count": int((~removidas).sum()),
            "sample_removed": valores, "sheet_version": versao}


def _exigir_versao_da_previa(session, aba: str, versao: Optional[int]) -> None:
    if versao is None:
        return
    if session.sheets.versao_lida(aba) != versao:
        raise SheetVersionConflict(f"Sheet '{aba}' changed after the preview")
    # Mesma checagem repetida na gravacao, sob a trava da aba
    session.sheets.exigir_versao(aba, versao)

@router.post("/remove-contaminants", dependencies=LIMITE_EDICAO)
def remove_contaminants(
    req: RemoveContaminantsRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Remove linhas onde a coluna alvo contem a palavra-chave"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    df = session.sheets[req.sheet_name.lower()]
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.target_column}' not found in sheet")

    padrao = _compilar_padrao(req.keyword)
    try:
        initial_count = len(df)
        # Rota sincrona roda no threadpool: uma expressao cara nao trava as demais requisicoes
        removidas = _linhas_que_casam(df[req.target_column], padrao)
        if req.dry_run:
            return _previa_remocao(df, removidas, req.target_column, session.sheets.versao_lida(req.sheet_name))
        _exigir_versao_da_previa(session, req.sheet_name, req.expected_version)
        df_filtered = df[~removidas].copy()
        removed_count = initial_count - len(df_filtered)

        session.sheets[req.sheet_name.lower()] = df_filtered
        data = session.get_sheet_data(req.sheet_name.lower())
        
        return {
            "success": True, 
            "message": f"{removed_count} rows matching '{req.keyword}' were removed",
            "removed_count": removed_count,
            "data": data
        }
    except RegexLenta:
        raise HTTPException(status_code=400, detail="Pattern takes too long to evaluate on this sheet. Simplify the regular expression.")
    except SheetVersionConflict as e:
        raise HTTPException(status_code=409, detail=f"{e}. Reload the sheet and try again")
    except Exception as e:
        logger.error(f"Error removing contaminants: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


class FilterNumericRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str
    operator: str
    threshold: float
    dry_run: bool = False
    expected_version: Optional[int] = None

@router.post("/filter-numeric", dependencies=LIMITE_EDICAO)
def filter_numeric(
    req: FilterNumericRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Filtra linhas comparando a coluna alvo com o threshold especificado usando o operador."""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    df = session.sheets[req.sheet_name.lower()]
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.target_column}' not found in sheet")

    if req.operator not in ["<", "<=", ">", ">=", "=="]:
        raise HTTPException(status_code=400, detail="Invalid operator. Use <, <=, >, >= or ==")

    try:
        initial_count = len(df)
        col_numeric = pd.to_numeric(df[req.target_column], errors='coerce')
        
        if req.operator == "<":
            mask = col_numeric < req.threshold
        elif req.operator == "<=":
            mask = col_numeric <= req.threshold
        elif req.operator == ">":
            mask = col_numeric > req.threshold
        elif req.operator == ">=":
            mask = col_numeric >= req.threshold
        elif req.operator == "==":
            mask = col_numeric == req.threshold
            
        mantidas = mask.fillna(False).astype(bool)
        if req.dry_run:
            return _previa_remocao(df, ~mantidas, req.target_column, session.sheets.versao_lida(req.sheet_name))
        _exigir_versao_da_previa(session, req.sheet_name, req.expected_version)
        df_filtered = df[mantidas].copy()
        removed_count = initial_count - len(df_filtered)

        session.sheets[req.sheet_name.lower()] = df_filtered
        data = session.get_sheet_data(req.sheet_name.lower())
        
        return {
            "success": True, 
            "message": f"Filter '{req.target_column} {req.operator} {req.threshold}' applied. {removed_count} rows removed.",
            "removed_count": removed_count,
            "data": data
        }
    except SheetVersionConflict as e:
        raise HTTPException(status_code=409, detail=f"{e}. Reload the sheet and try again")
    except Exception as e:
        logger.error(f"Erro ao aplicar filtro numerico: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Internal server error. Please try again later.")


@router.get("/session/{session_id}")
def reopen_session(
    session_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
):
    """Reabre uma sessao existente pelo historico de tarefas ou pelo link do email"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found or expired")

    catalog = {name: session.sheet_summary(name) for name in session.sheets.keys()}
    return _resposta_sessao(session, {name: info for name, info in catalog.items() if info})


@router.delete("/session/{session_id}")
async def delete_session(
    session_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Remove sessao por acao explicita do usuario; tarefa ativa impede a exclusao"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")
    # Mesma trava da criacao de tarefa, para nenhuma ser aceita entre a checagem e a remocao
    async with trava_de_tarefas(db):
        if session_id in sessoes_com_tarefa_ativa([session_id]):
            raise HTTPException(status_code=409, detail="This session has a running background task. Cancel it before deleting the session.")
        remover_sessao(session_id)
        await db.rollback()
    return {"success": True}


# --- ESM-1v & Async Tasks ---

from fastapi import status
from app.models.async_task import AsyncTask
from app.processors.esm_predictor import _TORCH_AVAILABLE
from app.services.esm_service import criar_task

ESM_INDISPONIVEL = "ESM-1v predictions are not available on this server"


@router.get("/capabilities")
async def capabilities():
    """Recursos opcionais instalados neste servidor, para a interface esconder o que nao existe"""
    return {"esm": _TORCH_AVAILABLE, "esm_max_rows": settings.ESM_MAX_ROWS_USER}


class EsmRunRequest(BaseModel):
    session_id: str
    sheet_name: str
    col_sequence: str
    col_position: str
    col_old_aa: str
    col_new_aa: str
    notify_email: bool = False
    job_id: Optional[str] = None

@router.post("/run-esm1v", status_code=status.HTTP_202_ACCEPTED, dependencies=LIMITE_TAREFA)
async def run_esm1v(
    req: EsmRunRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia o calculo assincrono de score ESM-1v para as mutacoes da sheet"""
    if not _TORCH_AVAILABLE:
        raise HTTPException(status_code=503, detail=ESM_INDISPONIVEL)

    if user_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="ESM-1v scoring requires login. Create a free account or sign in to use this feature."
        )

    uid_str = str(user_id)
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    summary = session.sheet_summary(req.sheet_name)
    if summary is None:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    colunas_req = [req.col_sequence, req.col_position, req.col_old_aa, req.col_new_aa]
    for col in colunas_req:
        if col not in summary["columns"]:
            raise HTTPException(status_code=400, detail=f"Column '{col}' not found in sheet")

    total_rows = summary["row_count"]

    if total_rows > settings.ESM_MAX_ROWS_USER:
        raise HTTPException(
            status_code=413,
            detail=f"ESM-1v is limited to {settings.ESM_MAX_ROWS_USER} mutations per run (sheet has {total_rows} rows)."
        )

    if req.job_id is not None:
        try:
            uuid.UUID(req.job_id)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid job_id")

    if session.user_id is None:
        session.user_id = uid_str

    user_email = None
    notify_email = False
    from app.models.user import User
    user = await db.get(User, user_id)
    if user:
        user_email = user.email
        notify_email = bool(req.notify_email)

    # Contagem e criacao protegidas juntas contra submissoes simultaneas
    async with vaga_de_tarefa(db, uid_str, req.session_id, task_type="esm"):
        task_id = await criar_task(
            db=db,
            session_id=req.session_id,
            sheet_name=req.sheet_name,
            col_sequence=req.col_sequence,
            col_position=req.col_position,
            col_old_aa=req.col_old_aa,
            col_new_aa=req.col_new_aa,
            total_rows=total_rows,
            user_id=uid_str,
            user_email=user_email,
            notify_email=notify_email,
            job_id=req.job_id
        )

    return {
        "task_id": task_id,
        "status": "pending",
        "total_rows": total_rows,
        "check_status_url": f"/api/v1/analysis/task/{task_id}"
    }


@router.get("/task/{task_id}")
async def get_task_status(
    task_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status e progresso atual de uma task com verificacao de acesso"""
    task = await db.get(AsyncTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    uid_str = str(user_id) if user_id else None
    if task.user_id and task.user_id != uid_str:
        raise HTTPException(status_code=404, detail="Task not found")

    return {
        "status": task.status,
        "processed": task.progress,
        "total": task.total,
        "error": task.error
    }


@router.post("/task/{task_id}/cancel")
async def cancel_task(
    task_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Cancela uma task pendente ou em execucao"""
    task = await db.get(AsyncTask, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    uid_str = str(user_id) if user_id else None
    if task.user_id and task.user_id != uid_str:
        raise HTTPException(status_code=404, detail="Task not found")

    # Condicional no proprio UPDATE: nao transforma em cancelada uma task que o worker acabou de concluir
    res = await db.execute(
        sa_update(AsyncTask)
        .where(AsyncTask.id == task_id, AsyncTask.status.in_(("pending", "running")))
        .values(status="cancelled")
    )
    await db.commit()
    if res.rowcount == 1:
        return {"message": "Task cancelled successfully", "status": "cancelled"}

    await db.refresh(task)
    if task.status == "cancelled":
        return {"message": "Task was already cancelled", "status": "cancelled"}

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Task already finished (status: {task.status}) and cannot be cancelled"
    )


# --- ID MAPPING ---

from app.services.id_mapping_service import criar_task as criar_id_task
from app.services.id_mapping_service import obter_status as obter_id_status

class IdMappingRequest(BaseModel):
    session_id: str
    sheet_name: str
    col_origin: str

@router.post("/run-id-mapping", dependencies=LIMITE_TAREFA)
async def run_id_mapping(
    req: IdMappingRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia o VLOOKUP do ID Mapping em background usando o SQLite local"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    summary = session.sheet_summary(req.sheet_name)
    if summary is None:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' not found")

    if req.col_origin not in summary["columns"]:
        raise HTTPException(status_code=400, detail=f"Column '{req.col_origin}' not found in sheet")

    total_rows = summary["row_count"]
    # Contagem e criacao protegidas juntas contra submissoes simultaneas
    async with vaga_de_tarefa(db, uid_str, req.session_id):
        task_id = await criar_id_task(
            db,
            req.session_id,
            req.sheet_name,
            req.col_origin,
            total_rows,
            user_id=uid_str
        )

    return {"task_id": task_id, "total_rows": total_rows}


@router.get("/id-mapping-status/{task_id}")
async def id_mapping_status(
    task_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status atual da task de ID Mapping com verificação de autorização"""
    uid_str = str(user_id) if user_id else None
    status_task = await obter_id_status(db, task_id, user_id=uid_str)
    if status_task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return status_task


# --- COMPARE ---

from app.services.compare_service import criar_task as criar_compare_task
from app.services.compare_service import obter_status as obter_compare_status

class CompareRequest(BaseModel):
    session_id: str
    sheet_a: str
    sheet_b: str
    col_key: str

@router.post("/run-compare", dependencies=LIMITE_TAREFA)
async def run_compare(
    req: CompareRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia intersecao entre dois datasets em background"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    summaries = {}
    for sheet in (req.sheet_a, req.sheet_b):
        info = session.sheet_summary(sheet)
        if not info:
            raise HTTPException(status_code=404, detail=f"Sheet '{sheet}' not found")
        summaries[sheet] = set(info["columns"])

    if req.sheet_a.strip().lower() == req.sheet_b.strip().lower():
        raise HTTPException(status_code=400, detail="Sheets must be different")

    for sheet in (req.sheet_a, req.sheet_b):
        if req.col_key not in summaries[sheet]:
            raise HTTPException(status_code=400, detail=f"Column '{req.col_key}' not found in sheet '{sheet}'")

    # Contagem e criacao protegidas juntas contra submissoes simultaneas
    async with vaga_de_tarefa(db, uid_str, req.session_id):
        task_id = await criar_compare_task(
            db,
            req.session_id,
            req.sheet_a,
            req.sheet_b,
            req.col_key,
            user_id=uid_str
        )

    return {"task_id": task_id}


@router.get("/compare-status/{task_id}")
async def compare_status(
    task_id: str,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status de uma task de comparacao ou cross-validation com verificação de autorização"""
    uid_str = str(user_id) if user_id else None
    status_task = await obter_compare_status(db, task_id, user_id=uid_str)
    if status_task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    return status_task


from app.services.compare_service import criar_crossval_task

class CrossValRequest(BaseModel):
    session_id: str
    sheet_a: str
    sheet_b: str
    join_keys: List[str]
    score_col_a: str
    score_col_b: str
    margin_percentage: float
    higher_is_better: bool = True
    classification_threshold: float = 0.95
    classification_col: Optional[str] = None
    ppm_col: Optional[str] = None
    peaks_col: Optional[str] = None
    peptide_col: Optional[str] = None
    protein_col: Optional[str] = None

@router.post("/run-crossval", dependencies=LIMITE_TAREFA)
async def run_crossval(
    req: CrossValRequest,
    user_id: Optional[uuid.UUID] = Depends(get_optional_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia validacao cruzada entre dois datasets em background"""
    uid_str = str(user_id) if user_id else None
    session = obter_sessao(req.session_id, uid_str)
    if not session:
        raise HTTPException(status_code=404, detail="Session not found")

    summaries = {}
    for sheet in (req.sheet_a, req.sheet_b):
        info = session.sheet_summary(sheet)
        if not info:
            raise HTTPException(status_code=404, detail=f"Sheet '{sheet}' not found")
        summaries[sheet] = set(info["columns"])

    if req.sheet_a.strip().lower() == req.sheet_b.strip().lower():
        raise HTTPException(status_code=400, detail="Sheets must be different")

    if not req.join_keys:
        raise HTTPException(status_code=400, detail="At least one join_key must be specified")

    cols_a, cols_b = summaries[req.sheet_a], summaries[req.sheet_b]
    for key in req.join_keys:
        if key not in cols_a:
            raise HTTPException(status_code=400, detail=f"Join key '{key}' not found in sheet '{req.sheet_a}'")
        if key not in cols_b:
            raise HTTPException(status_code=400, detail=f"Join key '{key}' not found in sheet '{req.sheet_b}'")
    if req.score_col_a not in cols_a:
        raise HTTPException(status_code=400, detail=f"Column '{req.score_col_a}' not found in sheet '{req.sheet_a}'")
    if req.score_col_b not in cols_b:
        raise HTTPException(status_code=400, detail=f"Column '{req.score_col_b}' not found in sheet '{req.sheet_b}'")
    if req.classification_col and req.classification_col not in cols_b:
        raise HTTPException(status_code=400, detail=f"Column '{req.classification_col}' not found in sheet '{req.sheet_b}'")
    for opt_col in (req.ppm_col, req.peaks_col, req.peptide_col, req.protein_col):
        if opt_col:
            if opt_col not in cols_a:
                raise HTTPException(status_code=400, detail=f"Column '{opt_col}' not found in sheet '{req.sheet_a}'")
            if opt_col not in cols_b:
                raise HTTPException(status_code=400, detail=f"Column '{opt_col}' not found in sheet '{req.sheet_b}'")

    # Contagem e criacao protegidas juntas contra submissoes simultaneas
    async with vaga_de_tarefa(db, uid_str, req.session_id):
        task_id = await criar_crossval_task(
            db,
            req.session_id,
            req.sheet_a,
            req.sheet_b,
            req.join_keys,
            req.score_col_a,
            req.score_col_b,
            req.margin_percentage,
            req.higher_is_better,
            req.classification_threshold,
            user_id=uid_str,
            classification_col=req.classification_col,
            ppm_col=req.ppm_col,
            peaks_col=req.peaks_col,
            peptide_col=req.peptide_col,
            protein_col=req.protein_col,
        )

    return {"task_id": task_id}
