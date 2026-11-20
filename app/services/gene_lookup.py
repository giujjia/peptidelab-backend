import os
import sqlite3
import logging
import asyncio
import threading
from collections import OrderedDict
import pandas as pd
from typing import Iterable, Optional, Dict
from concurrent.futures import ThreadPoolExecutor

from app.core.references import leitura_de_referencias, publicacao_em_andamento

logger = logging.getLogger(__name__)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

DB_PATH = os.path.join(STORAGE_DIR, "data", "id_mappings.db")
_CACHE_MAX_SIZE = 50_000
_gene_cache: "OrderedDict[str, str]" = OrderedDict()
_cache_assinatura: Optional[tuple] = None
_cache_lock = threading.Lock()
_thread_pool = ThreadPoolExecutor(max_workers=5)


class GeneReferenceUnavailable(Exception):
    """Referencia de genes ausente ou ilegivel, diferente de ID sem correspondencia"""


def _validar_cache() -> None:
    # Cache vale apenas para a versao atual do arquivo de referencia
    global _cache_assinatura
    if publicacao_em_andamento(os.path.dirname(DB_PATH)):
        raise GeneReferenceUnavailable("Gene reference database is being updated")
    if not os.path.exists(DB_PATH):
        raise GeneReferenceUnavailable("Gene reference database not found")
    st = os.stat(DB_PATH)
    assinatura = (DB_PATH, st.st_mtime, st.st_size)
    with _cache_lock:
        if assinatura != _cache_assinatura:
            _gene_cache.clear()
            _cache_assinatura = assinatura


def _cache_put(key: str, value: str) -> None:
    with _cache_lock:
        _gene_cache[key] = value
        _gene_cache.move_to_end(key)
        if len(_gene_cache) > _CACHE_MAX_SIZE:
            _gene_cache.popitem(last=False)


def _lookup_one(cursor, gi_id: str) -> Optional[str]:
    cursor.execute("SELECT symbol FROM gene_symbols WHERE accession = ?", (gi_id,))
    simbolos = [r[0] for r in cursor.fetchall()]
    if not simbolos:
        base_id = gi_id.split(".")[0]
        cursor.execute("SELECT symbol FROM gene_symbols WHERE accession_base = ? ORDER BY accession", (base_id,))
        simbolos = [r[0] for r in cursor.fetchall()]
    distintos = list(dict.fromkeys(s for s in simbolos if s))
    return "|".join(distintos) if distintos else None


def _obter_simbolo_gene_db(gi_id: str) -> Optional[str]:
    gi_id = str(gi_id).strip()
    if not gi_id or gi_id.lower() == "n/a":
        return None

    _validar_cache()
    with _cache_lock:
        if gi_id in _gene_cache:
            _gene_cache.move_to_end(gi_id)
            return _gene_cache[gi_id]

    with leitura_de_referencias(os.path.dirname(DB_PATH)):
        conn = None
        try:
            conn = sqlite3.connect(DB_PATH)
            simbolo = _lookup_one(conn.cursor(), gi_id)
        except sqlite3.Error as e:
            raise GeneReferenceUnavailable("Gene reference database unreadable") from e
        finally:
            if conn is not None:
                conn.close()

    if simbolo:
        _cache_put(gi_id, simbolo)
    return simbolo


def lookup_gene_symbols_batch(raw_values: Iterable[str]) -> Dict[str, str]:
    _validar_cache()
    parsed = {}
    needed = set()
    for raw in raw_values:
        if pd.isna(raw) or not raw:
            parsed[raw] = []
            continue
        ids = [x.strip() for x in str(raw).split("|") if x.strip() and x.strip().lower() != "n/a"]
        parsed[raw] = ids
        for acc in ids:
            needed.add(acc)

    resolved: Dict[str, Optional[str]] = {}
    missing = []
    with _cache_lock:
        for acc in needed:
            if acc in _gene_cache:
                _gene_cache.move_to_end(acc)
                resolved[acc] = _gene_cache[acc]
            else:
                missing.append(acc)

    if missing:
        with leitura_de_referencias(os.path.dirname(DB_PATH)):
            conn = None
            try:
                conn = sqlite3.connect(DB_PATH)
                cursor = conn.cursor()
                for acc in missing:
                    simbolo = _lookup_one(cursor, acc)
                    resolved[acc] = simbolo
                    if simbolo:
                        _cache_put(acc, simbolo)
            except sqlite3.Error as e:
                raise GeneReferenceUnavailable("Gene reference database unreadable") from e
            finally:
                if conn is not None:
                    conn.close()

    out: Dict[str, str] = {}
    for raw, ids in parsed.items():
        genes = [resolved[acc] for acc in ids if resolved.get(acc)]
        out[raw] = ", ".join(genes) if genes else "N/A"
    return out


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

