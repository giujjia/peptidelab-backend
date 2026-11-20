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

PROTEIN_PATTERN = re.compile(r"human\.\d+\.protein\.faa\.gz")
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))
STORAGE_DIR = os.path.join(PROJECT_ROOT, "storage")

DATA_DIR = os.path.join(STORAGE_DIR, "data", "tmp_proteins")
OUTPUT_FILE = os.path.join(STORAGE_DIR, "data", "refseqHumanFullNP.fasta")
LOG_FILE = os.path.join(STORAGE_DIR, "data", "aggregate_proteins.log")
PREFIXES = ("NP_", "XP_", "YP_")


def setup_logging() -> None:
    setup_builder_logging(LOG_FILE)


def fetch_protein_files() -> List[str]:
    return fetch_matching_files(PROTEIN_PATTERN, BASE_URL)


def download_if_needed(filename: str) -> str:
    return download_file_if_needed(filename, DATA_DIR, BASE_URL, last_modified_fn=get_remote_last_modified)


def concatenate_proteins(file_paths: List[str]) -> None:
    concatenate_filtered_fasta(file_paths, OUTPUT_FILE, PREFIXES)


def main() -> None:
    setup_logging()
    logging.info("Iniciando agregacao de proteinas RefSeq humanas")
    protein_files = fetch_protein_files()
    try:
        local_files = [download_if_needed(fname) for fname in protein_files]
        concatenate_proteins(local_files)
        logging.info("Processo concluido com sucesso")
    finally:
        cleanup_dir(DATA_DIR)


if __name__ == "__main__":
    main()
