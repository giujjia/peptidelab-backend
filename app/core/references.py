"""Arquivos de referencia cientifica que o produto precisa para processar"""
import os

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
