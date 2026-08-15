import os
import logging
from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse

logger = logging.getLogger(__name__)

router = APIRouter()

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
EXAMPLE_FILE_PATH = os.path.join(PROJECT_ROOT, "app", "static", "examples", "peptide_processor_example.tsv")

@router.get("/example-file", status_code=200)
async def download_processor_example_file():
    """
    Endpoint público para download do arquivo modelo oficial de mutações HGVS.
    """
    if not os.path.exists(EXAMPLE_FILE_PATH):
        logger.error(f"Arquivo de exemplo não encontrado no caminho: {EXAMPLE_FILE_PATH}")
        raise HTTPException(status_code=404, detail="Arquivo de exemplo não encontrado no servidor")

    return FileResponse(
        EXAMPLE_FILE_PATH,
        media_type="text/tab-separated-values",
        filename="peptide_processor_example.tsv"
    )
