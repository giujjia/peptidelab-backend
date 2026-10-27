"""Resumo do processamento de um Job: linhas aceitas, rejeitadas com motivo e versoes substituidas

Fica em <outputs>/<job_id>_summary.json, ao lado das saidas do Job
"""
import json
import logging
import os
from typing import Any, Dict, Optional

logger = logging.getLogger(__name__)

# Quantidade de linhas detalhadas guardadas; o total continua exato
MAX_DETALHES = 200


def caminho_resumo(job) -> Optional[str]:
    if not getattr(job, "output_fasta_path", None) or getattr(job, "id", None) is None:
        return None
    return os.path.join(os.path.dirname(job.output_fasta_path), f"{job.id}_summary.json")


def _itens(pares) -> list:
    return [{"line": linha, "reason": motivo} for linha, motivo in list(pares)[:MAX_DETALHES]]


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
            return json.load(f)
    except (OSError, ValueError) as e:
        logger.warning(f"Resumo do Job {job.id} ilegivel: {e}")
        return None
