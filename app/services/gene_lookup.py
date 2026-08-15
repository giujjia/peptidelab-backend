import os
import sqlite3
import logging
import asyncio
import pandas as pd
from typing import Optional, Dict
from concurrent.futures import ThreadPoolExecutor

logger = logging.getLogger(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

DB_PATH = os.path.join(STORAGE_DIR, "data", "id_mappings.db")
_gene_cache: Dict[str, str] = {}
_thread_pool = ThreadPoolExecutor(max_workers=5)

def _obter_simbolo_gene_db(gi_id: str) -> Optional[str]:
    gi_id = str(gi_id).strip()
    if not gi_id or gi_id.lower() == "n/a":
        return None

    if gi_id in _gene_cache:
        return _gene_cache[gi_id]

    if not os.path.exists(DB_PATH):
        logger.warning(f"Banco de dados de IDs nao encontrado em {DB_PATH}")
        return None

    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        
        cursor.execute("SELECT symbol FROM gene_symbols WHERE accession = ?", (gi_id,))
        row = cursor.fetchone()
        
        if not row:
            base_id = gi_id.split(".")[0]
            cursor.execute("SELECT symbol FROM gene_symbols WHERE accession_base = ?", (base_id,))
            row = cursor.fetchone()
            
        conn.close()
        
        simbolo = row[0] if row else None
        if simbolo:
            _gene_cache[gi_id] = simbolo
        return simbolo

    except Exception as e:
        logger.error(f"Erro ao buscar simbolo do gene para {gi_id}: {e}")
        return None

async def get_gene_symbol(gi_id: str) -> Optional[str]:
    if str(gi_id).strip() in _gene_cache:
        return _gene_cache[str(gi_id).strip()]
        
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_thread_pool, _obter_simbolo_gene_db, gi_id)

async def locci_to_gene_symbols(protein_locci: str) -> str:
    if pd.isna(protein_locci) or not protein_locci:
        return "N/A"

    ids = [x.strip() for x in str(protein_locci).split('|') if x.strip()]
    
    tasks = [get_gene_symbol(_id) for _id in ids]
    genes = await asyncio.gather(*tasks)
    
    genes = list(filter(None, genes))
    return ", ".join(genes) if genes else "N/A"

