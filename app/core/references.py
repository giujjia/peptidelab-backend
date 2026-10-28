"""Arquivos de referencia cientifica que o produto precisa para processar"""
import os
import time

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REFERENCE_DIR = os.path.join(PROJECT_ROOT, "storage", "data")

# Nome publico do componente e arquivo publicado em REFERENCE_DIR
REFERENCE_FILES = {
    "refseq_proteins": "refseqHumanFullNP.fasta",
    "refseq_rna": "refseqHumanFullNM.fasta",
    "nm_cds_positions": "nm_cds_positions.tsv",
    "nm_np": "nm.np.txt",
    "id_mappings": "id_mappings.db",
}

MANIFEST_FILE = "references_manifest.json"


def reference_path(name: str, base_dir: str = REFERENCE_DIR) -> str:
    return os.path.join(base_dir, REFERENCE_FILES[name])

# Marca de troca em andamento; consumidores esperam enquanto ela existir
PUBLISHING_FLAG = ".references.publishing"
# Troca leva segundos; marca mais antiga que isso sobrou de uma falha e e ignorada
PUBLISHING_FLAG_STALE_SECONDS = 600


def publicacao_em_andamento(base_dir: str = None) -> bool:
    caminho = os.path.join(base_dir or REFERENCE_DIR, PUBLISHING_FLAG)
    try:
        return time.time() - os.path.getmtime(caminho) < PUBLISHING_FLAG_STALE_SECONDS
    except OSError:
        return False
