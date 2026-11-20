import logging
import os
import re
from typing import List

from app.scripts.builders._refseq_ftp import (
    BASE_URL,
    NETWORK_TIMEOUT,
    cleanup_dir,
    concatenate_filtered_fasta,
    download_file_if_needed,
    fetch_matching_files,
    get_remote_last_modified,
    setup_builder_logging,
)

PADRAO_RNA = re.compile(r"human\.\d+\.rna\.fna\.gz")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

PASTA_DADOS = os.path.join(STORAGE_DIR, "data", "tmp_rna")
ARQUIVO_SAIDA = os.path.join(STORAGE_DIR, "data", "refseqHumanFullNM.fasta")
ARQUIVO_LOG = os.path.join(STORAGE_DIR, "data", "aggregate_rna.log")
PREFIXES = ("NM_", "XM_")


def configurar_logging() -> None:
    setup_builder_logging(ARQUIVO_LOG)


def listar_arquivos_rna() -> List[str]:
    return fetch_matching_files(PADRAO_RNA, BASE_URL)


def baixar_se_necessario(nome_arquivo: str) -> str:
    return download_file_if_needed(nome_arquivo, PASTA_DADOS, BASE_URL, last_modified_fn=get_remote_last_modified)


def concatenar_fastas(caminhos_arquivos: List[str]) -> None:
    concatenate_filtered_fasta(caminhos_arquivos, ARQUIVO_SAIDA, PREFIXES)


def main() -> None:
    configurar_logging()
    logging.info("Iniciando agregacao dos arquivos RefSeq RNA humanos")
    arquivos_rna = listar_arquivos_rna()
    try:
        caminhos_locais = [baixar_se_necessario(nome) for nome in arquivos_rna]
        concatenar_fastas(caminhos_locais)
        logging.info("Processo finalizado com sucesso")
    finally:
        cleanup_dir(PASTA_DADOS)


if __name__ == "__main__":
    main()
