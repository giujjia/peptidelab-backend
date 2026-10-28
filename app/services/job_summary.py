"""Resumo do processamento de um Job: linhas aceitas, rejeitadas com motivo e versoes substituidas

Fica em <outputs>/<job_id>_summary.json, ao lado das saidas do Job
"""
import json
import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Linhas detalhadas enviadas a tela; o arquivo do ZIP guarda todas
MAX_DETALHES = 200


# Sufixos da saida FASTA principal; o resumo usa o mesmo prefixo da execucao publicada
_SUFIXOS_FASTA = ("_output.fasta", "_frameshift.fasta")


def caminho_resumo(job) -> Optional[str]:
    fasta = getattr(job, "output_fasta_path", None)
    if not fasta or getattr(job, "id", None) is None:
        return None
    pasta, nome = os.path.split(fasta)
    for sufixo in _SUFIXOS_FASTA:
        if nome.endswith(sufixo):
            return os.path.join(pasta, nome[:-len(sufixo)] + "_summary.json")
    return os.path.join(pasta, f"{job.id}_summary.json")


def _itens(pares) -> list:
    return [{"line": linha, "reason": motivo} for linha, motivo in pares]


def montar_resumo(resumo: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """Converte o resumo devolvido pelos processadores no formato publico"""
    if not isinstance(resumo, dict):
        return None
    rejeitadas = resumo.get("rejeitadas", [])
    substituicoes = resumo.get("substituicoes", [])
    return {
        "accepted": resumo.get("aceitas", 0),
        "rejected": len(rejeitadas),
        "rejected_lines": _itens(rejeitadas),
        "replaced_versions": len(substituicoes),
        "replaced_lines": _itens(substituicoes),
    }


def gravar_resumo(caminho: str, resumo: Optional[Dict[str, Any]]) -> None:
    try:
        publico = montar_resumo(resumo)
        if publico is None:
            return
        with open(caminho, "w") as f:
            json.dump(publico, f)
    except Exception as e:
        # Resumo e informativo; falha nao invalida o Job
        logger.warning(f"Resumo do Job nao gravado em {caminho}: {e}")


def ler_resumo(job) -> Optional[Dict[str, Any]]:
    caminho = caminho_resumo(job)
    if not caminho or not os.path.exists(caminho):
        return None
    try:
        with open(caminho) as f:
            resumo = json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"Resumo do Job {job.id} ilegivel: {e}")
        return None
    # A resposta leva so o inicio das listas; os totais continuam exatos
    for chave in ("rejected_lines", "replaced_lines"):
        if isinstance(resumo.get(chave), list):
            resumo[chave] = resumo[chave][:MAX_DETALHES]
    return resumo
