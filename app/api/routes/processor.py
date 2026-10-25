import os
import uuid
import shutil
import zipfile
import logging
from typing import Optional, Dict, Any
from fastapi import APIRouter, Depends, HTTPException, BackgroundTasks, Query
from fastapi.responses import FileResponse, JSONResponse
from app.core.rate_limiter import rate_limiter
from starlette.concurrency import run_in_threadpool

from app.schemas.job import MutationType
from app.processors.missense import process_missense
from app.processors.indel import process_indel
from app.processors.frameshift import process_frameshift
from app.processors.stoploss import process_stoploss

logger = logging.getLogger(__name__)

router = APIRouter()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
EXAMPLES_DIR = os.path.join(PROJECT_ROOT, "app", "static", "examples")

REF_NP = os.path.join(PROJECT_ROOT, "storage", "data", "refseqHumanFullNP.fasta")
REF_NM = os.path.join(PROJECT_ROOT, "storage", "data", "refseqHumanFullNM.fasta")
NM_CDS = os.path.join(PROJECT_ROOT, "storage", "data", "nm_cds_positions.tsv")

EXAMPLE_MAP = {
    "missense": {"file": "missense_example.tsv", "media_type": "text/tab-separated-values", "type": MutationType.missense},
    "indel": {"file": "indel_example.tsv", "media_type": "text/tab-separated-values", "type": MutationType.indel},
    "frameshift": {"file": "frameshift_example.tsv", "media_type": "text/tab-separated-values", "type": MutationType.frameshift},
    "stoploss": {"file": "stoploss_example.tsv", "media_type": "text/tab-separated-values", "type": MutationType.stoploss},
    "id_mapping": {"file": "id_mapping_example.tsv", "media_type": "text/tab-separated-values", "type": None},
    "esm": {"file": "esm_example.tsv", "media_type": "text/tab-separated-values", "type": None},
    "analysis": {"file": "analysis_example.xlsx", "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "type": None},
    "compare_a": {"file": "compare_example_a.xlsx", "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "type": None},
    "compare_b": {"file": "compare_example_b.xlsx", "media_type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "type": None},
}

def cleanup_temp_dir(path: str) -> None:
    try:
        if os.path.exists(path):
            shutil.rmtree(path)
            logger.info(f"Limpeza efêmera concluída: {path}")
    except Exception as e:
        logger.error(f"Erro ao limpar pasta efêmera {path}: {e}")

@router.get("/example-file", status_code=200)
async def download_processor_example_file():
    """Endpoint legado para download do exemplo missense/peptide."""
    path = os.path.join(EXAMPLES_DIR, "peptide_processor_example.tsv")
    if not os.path.exists(path):
        path = os.path.join(EXAMPLES_DIR, "missense_example.tsv")
    if not os.path.exists(path):
        raise HTTPException(status_code=404, detail="Arquivo de exemplo não encontrado no servidor")
    return FileResponse(path, media_type="text/tab-separated-values", filename="peptide_processor_example.tsv")

@router.get("/examples", status_code=200)
async def list_available_examples() -> Dict[str, Any]:
    """Retorna o catálogo de exemplos disponíveis para todos os módulos do PeptideLab."""
    return {
        "examples": {
            key: {
                "filename": val["file"],
                "media_type": val["media_type"],
                "runnable": val["type"] is not None
            }
            for key, val in EXAMPLE_MAP.items()
        }
    }

@router.get("/examples/{mutation_type}", status_code=200)
async def get_example(
    mutation_type: str,
    download: bool = Query(False, description="Se true faz o download do arquivo físico")
):
    """
    Retorna o texto de exemplo para preenchimento de formulário ou arquivo para download.
    """
    if mutation_type not in EXAMPLE_MAP:
        raise HTTPException(
            status_code=404, 
            detail=f"Tipo de exemplo '{mutation_type}' não encontrado. Tipos disponíveis: {list(EXAMPLE_MAP.keys())}"
        )
    
    meta = EXAMPLE_MAP[mutation_type]
    file_path = os.path.join(EXAMPLES_DIR, meta["file"])
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Arquivo de exemplo não encontrado")

    if download or meta["file"].endswith(".xlsx"):
        return FileResponse(file_path, media_type=meta["media_type"], filename=meta["file"])

    with open(file_path, "r", encoding="utf-8") as f:
        content = f.read()

    return {
        "mutation_type": mutation_type,
        "filename": meta["file"],
        "content": content
    }

@router.post("/run-example/{mutation_type}", status_code=200, dependencies=[Depends(rate_limiter(limite=5, janela=60))])
async def run_ephemeral_example(
    mutation_type: str,
    background_tasks: BackgroundTasks
):
    """
    Executa o exemplo específico de forma 100% efêmera:
    - Não persiste Job no banco de dados.
    - Não consome cota do usuário.
    - Gera ZIP de saída e agenda exclusão imediata dos temporários.
    """
    if mutation_type not in EXAMPLE_MAP or EXAMPLE_MAP[mutation_type]["type"] is None:
        raise HTTPException(status_code=400, detail=f"Exemplo '{mutation_type}' não suporta execução direta.")

    meta = EXAMPLE_MAP[mutation_type]
    file_path = os.path.join(EXAMPLES_DIR, meta["file"])
    if not os.path.exists(file_path):
        raise HTTPException(status_code=404, detail="Arquivo de exemplo base não encontrado")

    request_uuid = str(uuid.uuid4())
    base_storage = os.environ.get("TEST_STORAGE_PATH", os.path.join(PROJECT_ROOT, "storage"))
    temp_dir = os.path.join(base_storage, "guest", f"example_{request_uuid}")
    os.makedirs(temp_dir, exist_ok=True)

    input_file = os.path.join(temp_dir, meta["file"])
    shutil.copyfile(file_path, input_file)

    base_out = os.path.join(temp_dir, "output")
    mtype = meta["type"]

    try:
        if mtype == MutationType.missense:
            out_fasta = f"{base_out}_output.fasta"
            out_tsv = f"{base_out}_relation.tsv"
            out_dbf = f"{base_out}_dbf.fasta"
            await run_in_threadpool(process_missense, input_file, REF_NP, out_fasta, out_tsv, out_dbf)

        elif mtype == MutationType.indel:
            out_fasta = f"{base_out}_output.fasta"
            out_tsv = f"{base_out}_relation.tsv"
            out_dbf = f"{base_out}_dbf.fasta"
            await run_in_threadpool(process_indel, input_file, REF_NP, out_fasta, out_tsv, out_dbf)

        elif mtype == MutationType.frameshift:
            out_fasta = f"{base_out}_frameshift.fasta"
            out_inframe = f"{base_out}_inframe.fasta"
            out_ext = f"{base_out}_ext.fasta"
            await run_in_threadpool(process_frameshift, input_file, REF_NM, NM_CDS, out_fasta, out_inframe, out_ext)

        elif mtype == MutationType.stoploss:
            out_fasta = f"{base_out}_output.fasta"
            out_tsv = f"{base_out}_relation.tsv"
            await run_in_threadpool(process_stoploss, input_file, REF_NM, NM_CDS, out_fasta, out_tsv)

        zip_path = os.path.join(temp_dir, f"peptidelab_example_{mutation_type}.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(temp_dir):
                for file_name in files:
                    fp = os.path.join(root, file_name)
                    if fp != input_file and fp != zip_path:
                        z.write(fp, arcname=file_name)

        if not os.path.exists(zip_path) or os.path.getsize(zip_path) == 0:
            raise ValueError("Falha ao gerar arquivo ZIP de resultados do exemplo")

        background_tasks.add_task(cleanup_temp_dir, temp_dir)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"peptidelab_example_{mutation_type}.zip"
        )
    except Exception as e:
        if os.path.exists(temp_dir):
            shutil.rmtree(temp_dir, ignore_errors=True)
        logger.error(f"Erro ao rodar exemplo efêmero de {mutation_type}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Erro ao processar exemplo: {str(e)}")
