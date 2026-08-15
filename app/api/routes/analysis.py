import os
import asyncio
import logging
import pandas as pd
from fastapi import APIRouter, Depends, UploadFile, File, HTTPException, Query
from fastapi.responses import StreamingResponse
from app.auth.security import get_current_user_id
from app.core.database import get_db
from sqlalchemy.ext.asyncio import AsyncSession
from app.services.analysis_session import (
    criar_sessao, obter_sessao, remover_sessao, detectar_colunas
)
from pydantic import BaseModel
from typing import Dict, List, Optional
import io
from app.services.gene_lookup import locci_to_gene_symbols

logger = logging.getLogger(__name__)
router = APIRouter()

EXAMPLE_DATA_PATH = "/app/storage/data/example_data.xlsx"

@router.post("/upload")
async def upload_analysis_file(
    files: List[UploadFile] = File(...),
    user_id: str = Depends(get_current_user_id),
):
    """Recebe Excel, valida sheets, cria sessao e retorna sugestoes de mapeamento"""
    if not files:
        raise HTTPException(status_code=400, detail="Nenhum arquivo enviado")

    from app.services.storage import save_upload_file

    try:
        sheets = {}
        
        for file in files:
            if not file.filename:
                continue
                
            ext = os.path.splitext(file.filename)[1].lower()
            if ext not in (".xlsx", ".xls", ".csv"):
                raise HTTPException(status_code=400, detail=f"Formato nao suportado ({file.filename}). Use .xlsx, .xls ou .csv")
                
            base_name = os.path.splitext(file.filename)[0].lower()

            try:
                try:
                    temp_path = await save_upload_file(file, category="analysis")
                except ValueError as val_err:
                    raise HTTPException(status_code=400, detail=str(val_err))

                try:
                    if ext == ".csv":
                        df = pd.read_csv(temp_path)
                        sheet_name = f"{base_name}_data" if len(files) > 1 else "data"
                        sheets[sheet_name] = df
                    else:
                        sheets_raw = pd.read_excel(temp_path, sheet_name=None)
                        for name, df in sheets_raw.items():
                            sheet_name = f"{base_name}_{name.lower()}" if len(files) > 1 else name.lower()
                            sheets[sheet_name] = df
                finally:
                    if os.path.exists(temp_path):
                        try:
                            os.remove(temp_path)
                        except Exception:
                            pass
            except Exception as e:
                raise HTTPException(status_code=400, detail=f"Erro ao processar {file.filename}: {str(e)}")

        if not sheets:
            raise HTTPException(status_code=400, detail="Nenhuma sheet encontrada nos arquivos enviados")

        # Cria sessao
        session = criar_sessao(sheets, str(user_id))

        # Auto-detecta colunas
        sugestoes = detectar_colunas(sheets)

        # Info basica das sheets
        sheets_info = {}
        for name, df in sheets.items():
            sheets_info[name] = {
                "columns": df.columns.tolist(),
                "row_count": len(df),
            }

        return {
            "session_id": session.session_id,
            "sheets": sheets_info,
            "suggested_mapping": sugestoes,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Erro no upload: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


class ColumnMappingRequest(BaseModel):
    session_id: str
    mapping: Dict[str, Dict[str, str]]

@router.post("/confirm-mapping")
async def confirm_column_mapping(
    req: ColumnMappingRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Confirma mapeamento de colunas e retorna dados da primeira sheet"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    session.column_mapping = req.mapping

    # Retorna dados paginados da primeira sheet
    first_sheet = list(session.sheets.keys())[0]
    data = session.get_sheet_data(first_sheet)

    return {
        "success": True,
        "active_sheet": first_sheet,
        "data": data,
    }


@router.get("/sheet/{session_id}/{sheet_name}")
async def get_sheet_data(
    session_id: str,
    sheet_name: str,
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=200),
    search: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user_id),
):
    """Retorna dados paginados e filtrados de uma sheet"""
    session = obter_sessao(session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    if sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{sheet_name}' nao encontrada")

    return session.get_sheet_data(sheet_name.lower(), page, page_size, search=search)


class ToggleColumnsRequest(BaseModel):
    session_id: str
    sheet_name: str
    hidden_columns: List[str]

@router.post("/toggle-columns")
async def toggle_columns(
    req: ToggleColumnsRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Atualiza colunas visiveis de uma sheet"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    hidden = session.hidden_columns
    hidden[req.sheet_name.lower()] = req.hidden_columns
    session.hidden_columns = hidden
    data = session.get_sheet_data(req.sheet_name.lower())

    return {"success": True, "data": data}


@router.get("/download/{session_id}")
async def download_excel(
    session_id: str,
    search: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user_id),
):
    """Gera Excel com dados atuais e filtrados e retorna para download"""
    session = obter_sessao(session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine="openpyxl") as writer:
        for sheet_name, df in session.sheets.items():
            visible_cols = [c for c in df.columns if c not in session.hidden_columns.get(sheet_name, [])]
            filtered_df = df[visible_cols]

            if search and not filtered_df.empty:
                mask = filtered_df.astype(str).apply(lambda row: row.str.contains(search, case=False, na=False)).any(axis=1)
                filtered_df = filtered_df[mask]

            filtered_df.to_excel(writer, sheet_name=sheet_name.title(), index=False)

    output.seek(0)

    return StreamingResponse(
        output,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment; filename=analysis_{session_id[:8]}.xlsx"},
    )


@router.post("/load-example")
async def load_example_data(
    user_id: str = Depends(get_current_user_id),
):
    """Carrega dataset de exemplo"""
    if not os.path.exists(EXAMPLE_DATA_PATH):
        raise HTTPException(status_code=404, detail="Arquivo de exemplo nao encontrado")

    try:
        sheets_raw = pd.read_excel(EXAMPLE_DATA_PATH, sheet_name=None)
        sheets = {name.lower(): df for name, df in sheets_raw.items()}

        session = criar_sessao(sheets, str(user_id))
        sugestoes = detectar_colunas(sheets)

        sheets_info = {}
        for name, df in sheets.items():
            sheets_info[name] = {
                "columns": df.columns.tolist(),
                "row_count": len(df),
            }

        return {
            "session_id": session.session_id,
            "sheets": sheets_info,
            "suggested_mapping": sugestoes,
        }
    except Exception as e:
        logger.error(f"Erro ao carregar exemplo: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/jobs")
async def listar_jobs_disponiveis(
    user_id: str = Depends(get_current_user_id),
):
    """Lista Jobs COMPLETED do usuario para conexao"""
    from app.core.database import AsyncSessionLocal
    from app.models.job import Job, JobStatus
    from sqlalchemy import select

    async with AsyncSessionLocal() as db:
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


class ConnectJobRequest(BaseModel):
    session_id: str
    job_id: str

@router.post("/connect-job")
async def conectar_job(
    req: ConnectJobRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """Conecta um Job a sessao, carregando o dbpepmutref com validação IDOR no SQL"""
    from app.models.job import Job, JobStatus
    from sqlalchemy import select
    import uuid

    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    try:
        job_uuid = uuid.UUID(req.job_id)
        user_uuid = uuid.UUID(user_id) if isinstance(user_id, str) else user_id
    except ValueError:
        raise HTTPException(status_code=404, detail="Job nao encontrado")

    result = await db.execute(
        select(Job).where(Job.id == job_uuid, Job.user_id == user_uuid)
    )
    job = result.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job nao encontrado")
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Job nao esta completo")
    if not job.output_dbpepmutref_path or not os.path.exists(job.output_dbpepmutref_path):
        raise HTTPException(status_code=404, detail="Arquivo dbpepmutref nao encontrado")

        # Carrega TSV na sessao
        try:
            df = pd.read_csv(job.output_dbpepmutref_path, sep="\t")
            session.dbpepmutref = df
            session.connected_job_id = req.job_id

            return {
                "success": True,
                "job_id": req.job_id,
                "mutation_type": job.mutation_type,
                "dbpepmutref_rows": len(df),
                "dbpepmutref_columns": df.columns.tolist(),
            }
        except Exception as e:
            logger.error(f"Erro ao ler dbpepmutref: {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=str(e))


@router.post("/disconnect-job")
async def desconectar_job(
    req: ColumnMappingRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Desconecta Job da sessao"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    session.connected_job_id = None
    session.dbpepmutref = None
    return {"success": True}

class AddGenesRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str

@router.post("/add-genes")
async def add_genes(
    req: AddGenesRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Adiciona a coluna Gene baseada em uma coluna alvo selecionada pelo usuário"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' nao encontrada")

    df = session.sheets[req.sheet_name.lower()]
    
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Coluna '{req.target_column}' nao encontrada na sheet")

    if 'Gene' in df.columns:
        # Se ja existe, substituimos ou retornamos erro? Vamos sobrescrever para permitir re-aplicar.
        pass

    try:
        unique_ids = df[req.target_column].dropna().unique()
        sem = asyncio.Semaphore(10)

        async def consultar_id(val):
            async with sem:
                res = await locci_to_gene_symbols(str(val))
                return val, res

        resultados = await asyncio.gather(*[consultar_id(val) for val in unique_ids])
        mapping = dict(resultados)

        gene_col = df[req.target_column].map(mapping).fillna("N/A")
        
        # Insere a coluna "Gene"
        if 'Gene' in df.columns:
            df['Gene'] = gene_col
        else:
            # Insere logo apos a coluna alvo
            pos = df.columns.get_loc(req.target_column)
            df.insert(pos + 1, "Gene", gene_col)
            
        # Salva o DataFrame atualizado de volta na sessao
        session.sheets[req.sheet_name.lower()] = df
        
        # Retorna a pagina 1
        data = session.get_sheet_data(req.sheet_name.lower())
        
        return {
            "success": True, 
            "message": f"Coluna 'Gene' adicionada com base em '{req.target_column}'",
            "data": data
        }
    except Exception as e:
        logger.error(f"Erro ao adicionar genes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

class AddProteinIdRequest(BaseModel):
    session_id: str
    target_sheet: str
    target_sequence_column: str

@router.post("/add-protein-id")
async def add_protein_id(
    req: AddProteinIdRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Mapeia o Protein ID do banco mutado (dbpepmutref) para a sheet destino usando a Sequencia como chave"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    if session.dbpepmutref is None:
        raise HTTPException(status_code=400, detail="No Job connected. Connect a Job first to load the database.")

    ts_name = req.target_sheet.lower()

    if ts_name not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Target sheet '{req.target_sheet}' not found")

    df_target = session.sheets[ts_name]
    df_db = session.dbpepmutref

    if req.target_sequence_column not in df_target.columns:
        raise HTTPException(status_code=400, detail=f"Column '{req.target_sequence_column}' not found in the current table")

    # Achar coluna de sequencia no dbpepmutref
    db_cols_lower = {c.lower(): c for c in df_db.columns}
    seq_col_db = None
    for cand in ["peptidesequence", "sequence", "peptide", "seq"]:
        if cand in db_cols_lower:
            seq_col_db = db_cols_lower[cand]
            break
            
    # Achar coluna de ID da proteina no dbpepmutref
    prot_col_db = None
    for cand in ["theproteinlocci", "protein_id", "protein", "locus", "id"]:
        if cand in db_cols_lower:
            prot_col_db = db_cols_lower[cand]
            break

    if not seq_col_db or not prot_col_db:
        raise HTTPException(status_code=400, detail="Could not detect Sequence or Protein columns in the connected database.")

    try:
        # Cria um dicionario de mapeamento: Sequencia db -> Protein ID db
        mapping = df_db.drop_duplicates(subset=[seq_col_db]).set_index(seq_col_db)[prot_col_db].to_dict()
        
        # Aplica o mapeamento no destino
        protein_col = df_target[req.target_sequence_column].map(mapping)
        
        col_name = "TheProteinLocci"
        
        if col_name in df_target.columns:
            df_target[col_name] = protein_col
        else:
            # Adiciona logo apos a sequencia no destino
            pos = df_target.columns.get_loc(req.target_sequence_column)
            df_target.insert(pos + 1, col_name, protein_col)
            
        session.sheets[ts_name] = df_target
        data = session.get_sheet_data(ts_name)
        
        return {
            "success": True, 
            "message": f"Protein IDs retrieved successfully from connected database",
            "data": data
        }
    except Exception as e:
        logger.error(f"Erro ao adicionar protein ID: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

class RemoveContaminantsRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str
    keyword: str = "contaminant"

@router.post("/remove-contaminants")
async def remove_contaminants(
    req: RemoveContaminantsRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Remove linhas onde a coluna alvo contem a palavra-chave"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' nao encontrada")

    df = session.sheets[req.sheet_name.lower()]
    
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Coluna '{req.target_column}' nao encontrada na sheet")

    try:
        initial_count = len(df)
        
        # Mantem apenas linhas que NAO contem a palavra-chave (case-insensitive) na coluna alvo
        # Pandas str.contains retorna NaN para valores nulos, entao preenchemos com False (para manter a linha)
        mask = ~df[req.target_column].astype(str).str.contains(req.keyword, case=False, na=False)
        df_filtered = df[mask].copy()
        
        removed_count = initial_count - len(df_filtered)
        
        session.sheets[req.sheet_name.lower()] = df_filtered
        data = session.get_sheet_data(req.sheet_name.lower())
        
        return {
            "success": True, 
            "message": f"{removed_count} linhas contendo '{req.keyword}' foram removidas",
            "removed_count": removed_count,
            "data": data
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

class FilterNumericRequest(BaseModel):
    session_id: str
    sheet_name: str
    target_column: str
    operator: str
    threshold: float

@router.post("/filter-numeric")
async def filter_numeric(
    req: FilterNumericRequest,
    user_id: str = Depends(get_current_user_id),
):
    """Filtra linhas comparando a coluna alvo com o threshold especificado usando o operador."""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    if req.sheet_name.lower() not in session.sheets:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' nao encontrada")

    df = session.sheets[req.sheet_name.lower()]
    
    if req.target_column not in df.columns:
        raise HTTPException(status_code=400, detail=f"Coluna '{req.target_column}' nao encontrada na sheet")

    if req.operator not in ["<", "<=", ">", ">=", "=="]:
        raise HTTPException(status_code=400, detail="Operador invalido. Use <, <=, >, >= ou ==")

    try:
        initial_count = len(df)
        
        # Converte a coluna para numérico (erros viram NaN)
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
            
        df_filtered = df[mask.fillna(False)].copy()
        
        removed_count = initial_count - len(df_filtered)
        
        session.sheets[req.sheet_name.lower()] = df_filtered
        data = session.get_sheet_data(req.sheet_name.lower())
        
        return {
            "success": True, 
            "message": f"Filtro '{req.target_column} {req.operator} {req.threshold}' aplicado. {removed_count} linhas removidas.",
            "removed_count": removed_count,
            "data": data
        }
    except Exception as e:
        logger.error(f"Erro ao aplicar filtro numerico: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))

@router.delete("/session/{session_id}")
async def delete_session(
    session_id: str,
    user_id: str = Depends(get_current_user_id),
):
    """Remove sessao manualmente"""
    session = obter_sessao(session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")
    remover_sessao(session_id)
    return {"success": True}


# --- ESM-1v ---

from app.processors.esm_predictor import _TORCH_AVAILABLE
from app.services.esm_service import criar_task, obter_status
from app.core.database import get_db
from sqlalchemy.ext.asyncio import AsyncSession


class EsmRunRequest(BaseModel):
    session_id: str
    sheet_name: str
    col_sequence: str
    col_position: str
    col_old_aa: str
    col_new_aa: str


@router.post("/run-esm1v")
async def run_esm1v(
    req: EsmRunRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia o calculo de score ESM-1v para todas as linhas da sheet"""
    if not _TORCH_AVAILABLE:
        raise HTTPException(
            status_code=503,
            detail="ESM-1v nao disponivel: torch e fair-esm nao estao instalados"
        )

    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    df = session.sheets.get(req.sheet_name)
    if df is None:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' nao encontrada")

    # valida que todas as colunas existem
    colunas_req = [req.col_sequence, req.col_position, req.col_old_aa, req.col_new_aa]
    for col in colunas_req:
        if col not in df.columns:
            raise HTTPException(status_code=400, detail=f"Coluna '{col}' nao encontrada na sheet")

    total_rows = len(df)
    task_id = await criar_task(
        db,
        req.session_id,
        req.sheet_name,
        req.col_sequence,
        req.col_position,
        req.col_old_aa,
        req.col_new_aa,
        total_rows
    )

    return {"task_id": task_id, "total_rows": total_rows}


@router.get("/esm-status/{task_id}")
async def esm_status(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status atual de uma task ESM-1v"""
    status = await obter_status(db, task_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Task nao encontrada")
    return status


# --- ID MAPPING ---

from app.services.id_mapping_service import criar_task as criar_id_task
from app.services.id_mapping_service import obter_status as obter_id_status

class IdMappingRequest(BaseModel):
    session_id: str
    sheet_name: str
    col_origin: str

@router.post("/run-id-mapping")
async def run_id_mapping(
    req: IdMappingRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia o VLOOKUP do ID Mapping em background usando o SQLite local"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    df = session.sheets.get(req.sheet_name)
    if df is None:
        raise HTTPException(status_code=404, detail=f"Sheet '{req.sheet_name}' nao encontrada")

    if req.col_origin not in df.columns:
        raise HTTPException(status_code=400, detail=f"Coluna '{req.col_origin}' nao encontrada na sheet")

    total_rows = len(df)
    task_id = await criar_id_task(
        db,
        req.session_id,
        req.sheet_name,
        req.col_origin,
        total_rows
    )

    return {"task_id": task_id, "total_rows": total_rows}


@router.get("/id-mapping-status/{task_id}")
async def id_mapping_status(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status atual da task de ID Mapping"""
    status = await obter_id_status(db, task_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Task nao encontrada")
    return status


# --- COMPARE ---

from app.services.compare_service import criar_task as criar_compare_task
from app.services.compare_service import obter_status as obter_compare_status

class CompareRequest(BaseModel):
    session_id: str
    sheet_a: str
    sheet_b: str
    col_key: str

@router.post("/run-compare")
async def run_compare(
    req: CompareRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia intersecao entre dois datasets em background"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    for sheet in (req.sheet_a, req.sheet_b):
        if session.sheets.get(sheet) is None:
            raise HTTPException(status_code=404, detail=f"Sheet '{sheet}' nao encontrada")

    if req.sheet_a == req.sheet_b:
        raise HTTPException(status_code=400, detail="As sheets precisam ser diferentes")

    task_id = await criar_compare_task(
        db,
        req.session_id,
        req.sheet_a,
        req.sheet_b,
        req.col_key
    )

    return {"task_id": task_id}


@router.get("/compare-status/{task_id}")
async def compare_status(
    task_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Retorna status de uma task de comparacao ou cross-validation"""
    status = await obter_compare_status(db, task_id)
    if status is None:
        raise HTTPException(status_code=404, detail="Task nao encontrada")
    return status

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

@router.post("/run-crossval")
async def run_crossval(
    req: CrossValRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Inicia validacao cruzada entre dois datasets em background"""
    session = obter_sessao(req.session_id, str(user_id))
    if not session:
        raise HTTPException(status_code=404, detail="Sessao nao encontrada")

    for sheet in (req.sheet_a, req.sheet_b):
        if session.sheets.get(sheet) is None:
            raise HTTPException(status_code=404, detail=f"Sheet '{sheet}' nao encontrada")

    if req.sheet_a == req.sheet_b:
        raise HTTPException(status_code=400, detail="As sheets precisam ser diferentes")

    if not req.join_keys:
        raise HTTPException(status_code=400, detail="Ao menos uma join_key deve ser especificada")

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
        req.classification_threshold
    )

    return {"task_id": task_id}
