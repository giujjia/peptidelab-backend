import os
import sqlite3
import logging
import asyncio
import pandas as pd
from typing import Optional, Dict
from concurrent.futures import ThreadPoolExecutor

from app.core.references import publicacao_em_andamento

logger = logging.getLogger(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

DB_PATH = os.path.join(STORAGE_DIR, "data", "id_mappings.db")
_gene_cache: Dict[str, str] = {}
_cache_assinatura: Optional[tuple] = None
_thread_pool = ThreadPoolExecutor(max_workers=5)


class GeneReferenceUnavailable(Exception):
    """Referencia de genes ausente ou ilegivel, diferente de ID sem correspondencia"""


def _validar_cache() -> None:
    # Cache vale apenas para a versao atual do arquivo de referencia
    global _cache_assinatura
    if publicacao_em_andamento(os.path.dirname(DB_PATH)):
        raise GeneReferenceUnavailable("Referencia de genes em atualizacao")
    if not os.path.exists(DB_PATH):
        raise GeneReferenceUnavailable(f"Referencia de genes nao encontrada em {DB_PATH}")
    st = os.stat(DB_PATH)
    assinatura = (DB_PATH, st.st_mtime, st.st_size)
    if assinatura != _cache_assinatura:
        _gene_cache.clear()
        _cache_assinatura = assinatura


def _obter_simbolo_gene_db(gi_id: str) -> Optional[str]:
    gi_id = str(gi_id).strip()
    if not gi_id or gi_id.lower() == "n/a":
        return None

    _validar_cache()
    if gi_id in _gene_cache:
        return _gene_cache[gi_id]

    conn = None
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute("SELECT symbol FROM gene_symbols WHERE accession = ?", (gi_id,))
        simbolos = [r[0] for r in cursor.fetchall()]

        if not simbolos:
            base_id = gi_id.split(".")[0]
            cursor.execute("SELECT symbol FROM gene_symbols WHERE accession_base = ? ORDER BY accession", (base_id,))
            simbolos = [r[0] for r in cursor.fetchall()]
    except sqlite3.Error as e:
        raise GeneReferenceUnavailable(f"Referencia de genes ilegivel: {e}") from e
    finally:
        if conn is not None:
            conn.close()

    # Versoes diferentes do accession com simbolos distintos ficam todas listadas
    distintos = list(dict.fromkeys(s for s in simbolos if s))
    simbolo = "|".join(distintos) if distintos else None
    if simbolo:
        _gene_cache[gi_id] = simbolo
    return simbolo


async def get_gene_symbol(gi_id: str) -> Optional[str]:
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

