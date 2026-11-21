from fastapi import (
    APIRouter,
    Depends,
    UploadFile,
    File,
    Form,
    HTTPException,
    BackgroundTasks,
)
from starlette.concurrency import run_in_threadpool
from app.processors.missense import process_missense
from app.processors.indel import process_indel
from app.processors.frameshift import process_frameshift
from app.processors.stoploss import process_stoploss
import shutil
from fastapi.responses import FileResponse, StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, text
from typing import List, Optional
from app.core.database import get_db
from app.auth.security import get_current_user_id
from app.models.job import Job, JobStatus
from app.schemas.job import JobResponse, MutationType
from app.services.storage import ensure_disk_space, save_upload_file
from app.services.job_summary import caminho_resumo, ler_resumo
from app.processors import dispatch
from app.core.references import get_storage_dir, publicacao_em_andamento, reference_path
from app.core.rate_limiter import rate_limiter
from app.core.config import settings
import os
import uuid
import zipfile
import io
import logging

logger = logging.getLogger(__name__)

REF_NP = reference_path("refseq_proteins")
REF_NM = reference_path("refseq_rna")
NM_CDS = reference_path("nm_cds_positions")

def cleanup_guest_dir(directory: str):
    try:
        if os.path.exists(directory):
            shutil.rmtree(directory)
    except Exception:
        pass


router = APIRouter()



def _tamanho_arquivo(path: Optional[str]) -> int:
    if path and os.path.exists(path):
        try:
            return os.path.getsize(path)
        except Exception:
            return 0
    return 0


async def get_user_storage_usage(user_id: uuid.UUID, db: AsyncSession) -> int:
    """Arquivos atuais, texto de entrada no banco e reserva de saida dos Jobs ativos"""
    result = await db.execute(select(Job).where(Job.user_id == user_id))
    jobs = result.scalars().all()
    total_size = 0
    for job in jobs:
        entrada = _tamanho_arquivo(job.file_url) + len((job.input_text or "").encode())
        total_size += entrada
        for path in (job.output_fasta_path, job.output_dbf_path, job.output_dbpepmutref_path,
                     job.output_inframe_path, job.output_ext_path):
            total_size += _tamanho_arquivo(path)
        if job.status in (JobStatus.PENDING, JobStatus.PROCESSING):
            total_size += entrada * settings.JOB_OUTPUT_RESERVE_FACTOR
    return total_size


async def _travar_cota_do_usuario(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Serializa checagem e criacao de Jobs do mesmo usuario ate o commit (PostgreSQL)"""
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(hashtext(:uid))"), {"uid": str(user_id)})


def _custo_de_entrada(tamanho: int) -> int:
    """Entrada nova mais a reserva de saida que ela recebe enquanto o Job estiver ativo"""
    return tamanho * (1 + settings.JOB_OUTPUT_RESERVE_FACTOR)


def _erro_cota() -> HTTPException:
    mb = settings.USER_STORAGE_QUOTA // (1024 * 1024)
    return HTTPException(
        status_code=400,
        detail=(
            f"Storage quota exceeded ({mb} MB). Please delete an old job to free up space. "
            f"Note: All result files are kept for up to {settings.JOB_RETENTION_DAYS} days."
        ),
    )

# Entrada do Processor e lida como texto linha a linha
JOB_INPUT_EXTENSIONS = {".txt", ".tsv", ".csv"}


def _formato_invalido(ext: str) -> str:
    return f"Unsupported file type '{ext or 'none'}'. Use a text file: .txt, .tsv or .csv"


# Saidas que cada tipo de mutacao gera, na ordem de exibicao
SAIDAS_POR_MUTACAO = {
    "missense": ("relation", "fasta", "dbf"),
    "indel": ("relation", "fasta", "dbf"),
    "frameshift": ("fasta", "inframe", "ext"),
    "stoploss": ("relation", "fasta"),
}


def _saidas_por_tipo(job: Job):
    caminhos = {
        "fasta": job.output_fasta_path,
        "relation": job.output_dbpepmutref_path,
        "dbf": job.output_dbf_path,
        "inframe": job.output_inframe_path,
        "ext": job.output_ext_path,
    }
    tipo = job.mutation_type.value if hasattr(job.mutation_type, "value") else str(job.mutation_type)
    return [(t, caminhos[t]) for t in SAIDAS_POR_MUTACAO.get(tipo, tuple(caminhos))]


async def _job_concluido_do_usuario(db: AsyncSession, job_id: str, user_id: uuid.UUID) -> Job:
    try:
        job_uuid = uuid.UUID(job_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Job not found or access denied")
    result = await db.execute(select(Job).where(Job.id == job_uuid, Job.user_id == user_id))
    job = result.scalars().first()
    if not job:
        raise HTTPException(status_code=404, detail="Job not found or access denied")
    if job.status != JobStatus.COMPLETED:
        raise HTTPException(status_code=400, detail="Job is not completed yet")
    return job


@router.post("/", response_model=JobResponse, status_code=201, dependencies=[Depends(rate_limiter(limite=5, janela=60))])
async def create_job(
    mutation_type: MutationType = Form(...),
    input_mode: str = Form(...),
    input_text: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    ensure_disk_space()
    await _travar_cota_do_usuario(db, user_id)

    ativos = await db.execute(
        select(func.count()).select_from(Job).where(
            Job.user_id == user_id, Job.status.in_((JobStatus.PENDING, JobStatus.PROCESSING))
        )
    )
    if ativos.scalar_one() >= settings.JOBS_MAX_ACTIVE_USER:
        raise HTTPException(
            status_code=429,
            detail=f"Limit of {settings.JOBS_MAX_ACTIVE_USER} running jobs reached. Wait for one to finish."
        )

    total_saved = (await db.execute(
        select(func.count()).select_from(Job).where(Job.user_id == user_id)
    )).scalar_one()
    if total_saved >= settings.JOBS_MAX_SAVED_USER:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Limit of {settings.JOBS_MAX_SAVED_USER} saved jobs reached. Delete an old job to free up space. "
                f"Note: All result files are kept for up to {settings.JOB_RETENTION_DAYS} days."
            ),
        )

    usage = await get_user_storage_usage(user_id, db)
    if usage >= settings.USER_STORAGE_QUOTA:
        raise _erro_cota()

    if input_mode not in ("text", "file"):
        raise HTTPException(status_code=400, detail="Invalid input_mode")

    if input_mode == "text":
        if not input_text:
            raise HTTPException(status_code=400, detail="Text input is required when input_mode is 'text'")
        lines = [l for l in input_text.strip().splitlines() if l.strip()]
        if len(lines) > 500:
            raise HTTPException(status_code=400, detail="Limit of 500 lines exceeded for text input.")
        if usage + _custo_de_entrada(len(input_text.encode())) > settings.USER_STORAGE_QUOTA:
            raise _erro_cota()
    
    file_url = None
    if input_mode == "file":
        if not file:
            raise HTTPException(status_code=400, detail="File is required when input_mode is 'file'")
        # O Job le so o arquivo, e o texto junto ficaria guardado fora da cota
        input_text = None
        try:
            file_url = await save_upload_file(file, allowed_extensions=JOB_INPUT_EXTENSIONS)
            uploaded_size = os.path.getsize(file_url) if os.path.exists(file_url) else 0
            if usage + _custo_de_entrada(uploaded_size) > settings.USER_STORAGE_QUOTA:
                if os.path.exists(file_url):
                    os.remove(file_url)
                raise _erro_cota()
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    job = Job(
        user_id=user_id,
        mutation_type=mutation_type,
        input_mode=input_mode,
        input_text=input_text,
        file_url=file_url
    )
    
    persistido = False
    try:
        db.add(job)
        await db.commit()
        persistido = True
        await db.refresh(job)
    except Exception:
        # Antes do commit o arquivo nao pertence a Job nenhum; depois dele o input e do Job
        if not persistido and file_url and os.path.exists(file_url):
            os.remove(file_url)
        raise

    resp = JobResponse.model_validate(job)
    resp.size_bytes = _tamanho_arquivo(job.file_url)
    return resp

@router.get("/", response_model=List[JobResponse])
async def list_jobs(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Job).where(Job.user_id == user_id).order_by(Job.created_at.desc()))
    jobs = result.scalars().all()
    resps = []
    for j in jobs:
        resp = JobResponse.model_validate(j)
        resp.size_bytes = sum(
            _tamanho_arquivo(p)
            for p in (j.file_url, j.output_fasta_path, j.output_dbf_path, j.output_dbpepmutref_path, j.output_inframe_path, j.output_ext_path)
        )
        resps.append(resp)
    return resps

@router.get("/{job_id}/outputs/zip")
async def download_all_outputs_zip(
    job_id: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    job = await _job_concluido_do_usuario(db, job_id, user_id)
        
    paths = [
        job.output_fasta_path,
        job.output_dbpepmutref_path,
        job.output_dbf_path,
        job.output_inframe_path,
        job.output_ext_path,
    ]
    resumo = caminho_resumo(job)
    if resumo:
        paths.append(resumo)
    existing_paths = [p for p in paths if p and os.path.exists(p)]
    
    if not existing_paths:
        raise HTTPException(status_code=404, detail="No output files found")

    def build_zip():
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
            for file_path in existing_paths:
                zip_file.write(file_path, arcname=os.path.basename(file_path))
        buffer.seek(0)
        return buffer

    # Compressao fora do event loop
    zip_buffer = await run_in_threadpool(build_zip)
    
    return StreamingResponse(
        zip_buffer, 
        media_type="application/zip", 
        headers={"Content-Disposition": f"attachment; filename=peptidelab_job_{job_id}_outputs.zip"}
    )

@router.get("/{job_id}/outputs")
async def list_outputs(
    job_id: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """Saidas produzidas pelo tipo de mutacao do Job e resumo de linhas aceitas e rejeitadas"""
    job = await _job_concluido_do_usuario(db, job_id, user_id)
    saidas = [
        {"type": tipo, "available": bool(path and os.path.exists(path))}
        for tipo, path in _saidas_por_tipo(job)
    ]
    return {"job_id": str(job.id), "mutation_type": job.mutation_type, "outputs": saidas, "summary": ler_resumo(job)}


@router.get("/{job_id}/outputs/{file_type}")
async def download_output(
    job_id: str,
    file_type: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    job = await _job_concluido_do_usuario(db, job_id, user_id)
        
    output_map = {
        "fasta": job.output_fasta_path,
        "relation": job.output_dbpepmutref_path,
        "dbf": job.output_dbf_path,
        "inframe": job.output_inframe_path,
        "ext": job.output_ext_path,
    }
    if file_type not in output_map:
        raise HTTPException(status_code=400, detail="Invalid file type. Use 'fasta', 'relation', 'dbf', 'inframe' or 'ext'")
    path = output_map[file_type]
        
    if not path or not os.path.exists(path):
        raise HTTPException(status_code=404, detail="File not found on server")
        
    filename = os.path.basename(path)
    return FileResponse(path, media_type="text/plain", filename=filename)

@router.delete("/{job_id}", status_code=200)
async def delete_job(
    job_id: str,
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    from app.services.job_lifecycle import JobLifecycleService, MSG_EM_EXECUCAO
    sucesso, msg, del_res = await JobLifecycleService.delete_user_job(db, job_id, user_id)
    if not sucesso:
        if msg == MSG_EM_EXECUCAO:
            raise HTTPException(status_code=409, detail=msg)
        raise HTTPException(status_code=400 if "Failed to delete" in msg else 404, detail=msg)
    return {
        "message": msg,
        "details": {
            "removed": [os.path.basename(p) for p in del_res.removed],
            "missing": [os.path.basename(p) for p in del_res.missing],
        },
    }


@router.post("/guest", dependencies=[Depends(rate_limiter(limite=3, janela=60))])
async def guest_analysis(
    background_tasks: BackgroundTasks,
    mutation_type: MutationType = Form(...),
    input_mode: str = Form(...),
    input_text: Optional[str] = Form(None),
    file: Optional[UploadFile] = File(None),
):
    if input_mode not in ("text", "file"):
        raise HTTPException(status_code=400, detail="Invalid input_mode")
    if publicacao_em_andamento():
        raise HTTPException(status_code=503, detail="Reference data is being updated. Try again in a minute.")
    ensure_disk_space()

    # 1. Validação de limites
    content = b""
    if input_mode == "text":
        if not input_text:
            raise HTTPException(status_code=400, detail="Text input is required when input_mode is 'text'")
        if len(input_text.encode("utf-8")) > 100 * 1024:
            raise HTTPException(status_code=400, detail="Text input exceeds the 100 KB limit for Guest Mode")
        muts = [line.strip() for line in input_text.strip().splitlines() if line.strip()]
        if len(muts) > 10:
            raise HTTPException(status_code=400, detail="Limit of 10 mutations exceeded for Guest Mode")
    else:
        if not file:
            raise HTTPException(status_code=400, detail="File is required when input_mode is 'file'")
        ext = os.path.splitext(file.filename or "")[1].lower()
        if ext not in JOB_INPUT_EXTENSIONS:
            raise HTTPException(status_code=400, detail=_formato_invalido(ext))
        # Limite de 100 KB e 10 mutacoes tambem no modo arquivo
        content = await file.read(100 * 1024 + 1)
        if len(content) > 100 * 1024:
            raise HTTPException(status_code=400, detail="File size exceeds the 100 KB limit for Guest Mode")
        muts = [line.strip() for line in content.decode("utf-8", errors="ignore").splitlines() if line.strip()]
        if len(muts) > 10:
            raise HTTPException(status_code=400, detail="Limit of 10 mutations exceeded for Guest Mode")

    request_uuid = str(uuid.uuid4())
    base_storage = get_storage_dir()
    guest_dir = os.path.join(base_storage, "guest", request_uuid)
    input_file = os.path.join(guest_dir, "input.txt")
    try:
        os.makedirs(guest_dir, exist_ok=True)
        if input_mode == "text":
            with open(input_file, "w") as f:
                f.write(input_text)
        else:
            with open(input_file, "wb") as f:
                f.write(content)

        base_out = os.path.join(guest_dir, "output")

        # 2. Executa processador correspondente assincronamente em threadpool
        with dispatch.sync_processor_slot():
            await run_in_threadpool(dispatch.executar, mutation_type, input_file, base_out,
                                    dispatch.processadores_de(globals()), REF_NP, REF_NM, NM_CDS)

        # 3. Compacta os arquivos de saída gerados no ZIP
        zip_path = os.path.join(guest_dir, "outputs.zip")
        with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
            for root, _, files in os.walk(guest_dir):
                for file_name in files:
                    file_p = os.path.join(root, file_name)
                    if file_p != input_file and file_p != zip_path:
                        z.write(file_p, arcname=file_name)

        if not os.path.exists(zip_path) or os.path.getsize(zip_path) == 0:
            raise ValueError("Failed to generate results ZIP file")

        # Agenda a limpeza do diretório
        background_tasks.add_task(cleanup_guest_dir, guest_dir)

        return FileResponse(
            zip_path,
            media_type="application/zip",
            filename=f"peptidelab_guest_{request_uuid[:8]}.zip"
        )

    except HTTPException:
        if os.path.exists(guest_dir):
            shutil.rmtree(guest_dir, ignore_errors=True)
        raise
    except Exception as e:
        if os.path.exists(guest_dir):
            try:
                shutil.rmtree(guest_dir)
            except Exception:
                pass
        if isinstance(e, UnicodeDecodeError):
            raise HTTPException(status_code=400, detail="The input must be a UTF-8 text file")
        # Falha do servidor (referencias ausentes, disco): detalhe so no log
        logger.error(f"Erro no processamento do visitante: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Processing failed on the server. Try again later.")
