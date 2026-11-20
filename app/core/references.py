"""Arquivos de referencia cientifica que o produto precisa para processar"""
import fcntl
import os
import time
from contextlib import contextmanager

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
STORAGE_ROOT = os.path.join(PROJECT_ROOT, "storage")
REFERENCE_DIR = os.path.join(STORAGE_ROOT, "data")


def get_storage_dir() -> str:
    from app.core.config import settings
    return os.environ.get("TEST_STORAGE_PATH") or settings.STORAGE_DIR or STORAGE_ROOT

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


# Troca que falhou e nao foi desfeita; so some com uma publicacao completa ou remocao manual
INCONSISTENT_FLAG = ".references.inconsistent"
# Leitores seguram em modo compartilhado; a publicacao pede exclusivo antes de trocar arquivos
READ_LOCK_FILE = ".references.read.lock"


def referencias_inconsistentes(base_dir: str = None) -> bool:
    return os.path.exists(os.path.join(base_dir or REFERENCE_DIR, INCONSISTENT_FLAG))


def publicacao_em_andamento(base_dir: str = None) -> bool:
    if referencias_inconsistentes(base_dir):
        return True
    caminho = os.path.join(base_dir or REFERENCE_DIR, PUBLISHING_FLAG)
    try:
        return time.time() - os.path.getmtime(caminho) < PUBLISHING_FLAG_STALE_SECONDS
    except OSError:
        return False


@contextmanager
def leitura_de_referencias(base_dir: str = None):
    """Mantem o conjunto publicado fixo enquanto o bloco le os arquivos"""
    try:
        trava = open(os.path.join(base_dir or REFERENCE_DIR, READ_LOCK_FILE), "a")
    except OSError:
        trava = None
    if trava is None:
        # Sem pasta de referencias nao ha publicacao para coordenar
        yield
        return
    with trava:
        fcntl.flock(trava, fcntl.LOCK_SH)
        try:
            yield
        finally:
            fcntl.flock(trava, fcntl.LOCK_UN)
