"""Execucao de um processador de mutacao com os nomes de saida e o resumo padronizados

Usado pelo worker (Job), pelo modo visitante e pelos exemplos, que antes repetiam esta logica
"""
import contextlib
import os
import threading
from typing import Callable, Dict, Optional, Tuple
from fastapi import HTTPException

from app.core.references import leitura_de_referencias

from app.schemas.job import MutationType
from app.services.job_summary import gravar_resumo

_SYNC_PROCESSOR_SEM = threading.BoundedSemaphore(2)


@contextlib.contextmanager
def sync_processor_slot():
    if not _SYNC_PROCESSOR_SEM.acquire(blocking=False):
        raise HTTPException(status_code=503, detail="Processor is busy. Please try again in a moment.")
    try:
        yield
    finally:
        _SYNC_PROCESSOR_SEM.release()

# Sufixo de cada saida por tipo de mutacao, na ordem dos argumentos do processador
SAIDAS = {
    MutationType.missense: (("fasta", "_output.fasta"), ("relation", "_relation.tsv"), ("dbf", "_dbf.fasta")),
    MutationType.indel: (("fasta", "_output.fasta"), ("relation", "_relation.tsv"), ("dbf", "_dbf.fasta")),
    MutationType.frameshift: (("fasta", "_frameshift.fasta"), ("inframe", "_inframe.fasta"), ("ext", "_ext.fasta")),
    MutationType.stoploss: (("fasta", "_output.fasta"), ("relation", "_relation.tsv")),
}


def executar(
    mutation_type,
    input_file: str,
    base_out: str,
    processadores: Dict[MutationType, Callable],
    ref_np: str,
    ref_nm: str,
    nm_cds: str,
) -> Tuple[Dict[str, str], Optional[dict]]:
    """Roda o processador do tipo e grava <base_out>_summary.json; devolve caminhos das saidas e resumo

    processadores vem de quem chama, para que cada modulo resolva as funcoes no proprio namespace
    """
    tipo = MutationType(mutation_type)
    if tipo not in SAIDAS:
        raise ValueError(f"Unsupported mutation type: {mutation_type}")
    saidas = {nome: f"{base_out}{sufixo}" for nome, sufixo in SAIDAS[tipo]}
    caminhos = [saidas[nome] for nome, _ in SAIDAS[tipo]]
    # Referencias lidas de um unico conjunto publicado, sem troca no meio do processamento
    with leitura_de_referencias(os.path.dirname(ref_np)):
        if tipo in (MutationType.missense, MutationType.indel):
            resumo = processadores[tipo](input_file, ref_np, *caminhos)
        else:
            resumo = processadores[tipo](input_file, ref_nm, nm_cds, *caminhos)
    gravar_resumo(f"{base_out}_summary.json", resumo)
    return saidas, resumo


def processadores_de(modulo_globals: dict) -> Dict[MutationType, Callable]:
    """Funcoes de processamento como estao no modulo de quem chama no momento da chamada"""
    return {
        MutationType.missense: modulo_globals["process_missense"],
        MutationType.indel: modulo_globals["process_indel"],
        MutationType.frameshift: modulo_globals["process_frameshift"],
        MutationType.stoploss: modulo_globals["process_stoploss"],
    }
