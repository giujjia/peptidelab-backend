"""Constroi as referencias cientificas em area separada, valida e so entao publica o conjunto

Uso: python -m app.scripts.setup_references [--force]

O conjunto publicado so e substituido quando todas as etapas terminam e as contagens passam
nos minimos e na queda maxima em relacao a versao anterior, que fica preservada em .previous
"""
import fcntl
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime, timezone

from app.core.references import (
    REFERENCE_DIR, REFERENCE_FILES, MANIFEST_FILE, PUBLISHING_FLAG, INCONSISTENT_FLAG, READ_LOCK_FILE, reference_path,
)
from app.scripts.builders import build_refseq_proteins
from app.scripts.builders import build_refseq_rna
from app.scripts.builders import build_nm_np_and_cds
from app.scripts.builders import build_gene_symbols
from app.scripts.builders import build_id_mapping

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)

# Minimo de registros por componente; abaixo disso o download veio incompleto
MINIMOS = {
    "refseq_proteins": 10_000,
    "refseq_rna": 10_000,
    "nm_cds_positions": 10_000,
    "nm_np": 10_000,
    "gene_symbols": 10_000,
    "id_mapping": 10_000,
}
# Queda maxima aceita em relacao ao conjunto publicado antes
QUEDA_MAXIMA = 0.2

PREVIOUS_DIR = os.path.join(REFERENCE_DIR, ".previous")
LOCK_FILE = os.path.join(REFERENCE_DIR, ".references.lock")


class ReferenceValidationError(Exception):
    """Conjunto construido nao pode ser publicado"""


def _apontar_builders(destino: str) -> None:
    # Os builders leem estes caminhos em tempo de execucao
    build_refseq_proteins.OUTPUT_FILE = reference_path("refseq_proteins", destino)
    build_refseq_rna.ARQUIVO_SAIDA = reference_path("refseq_rna", destino)
    build_nm_np_and_cds.RESULT_FILE = reference_path("nm_cds_positions", destino)
    build_nm_np_and_cds.NM_NP_FILE = reference_path("nm_np", destino)
    build_gene_symbols.DB_PATH = reference_path("id_mappings", destino)
    build_id_mapping.DB_PATH = reference_path("id_mappings", destino)


def construir(destino: str) -> None:
    """Executa as cinco etapas; qualquer falha interrompe o conjunto"""
    _apontar_builders(destino)
    logging.info("--- ETAPA 1/5: Proteinas humanas (NP) ---")
    build_refseq_proteins.main()
    logging.info("--- ETAPA 2/5: RNA humano (NM) ---")
    build_refseq_rna.main()
    logging.info("--- ETAPA 3/5: Posicoes CDS (NM_NP) ---")
    build_nm_np_and_cds.main()
    logging.info("--- ETAPA 4/5: Simbolos de genes (TaxID 9606) ---")
    build_gene_symbols.build()
    logging.info("--- ETAPA 5/5: Mapeamento UniProt <-> RefSeq ---")
    build_id_mapping.build_mapping()


def _contar_fasta(caminho: str) -> int:
    with open(caminho, encoding="utf-8", errors="replace") as f:
        return sum(1 for linha in f if linha.startswith(">"))


def _contar_linhas(caminho: str, cabecalho: bool) -> int:
    with open(caminho, encoding="utf-8", errors="replace") as f:
        total = sum(1 for linha in f if linha.strip())
    return total - 1 if cabecalho and total else total


def compactar_sqlite(caminho: str) -> None:
    # Arquivo unico, sem -wal, para a troca ser um rename so
    conn = sqlite3.connect(caminho)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA journal_mode = DELETE")
        conn.execute("VACUUM")
    finally:
        conn.close()


def contar(destino: str) -> dict:
    """Registros por componente; arquivo ausente ou SQLite corrompido invalida o conjunto"""
    for nome in REFERENCE_FILES:
        caminho = reference_path(nome, destino)
        if not os.path.isfile(caminho) or os.path.getsize(caminho) == 0:
            raise ReferenceValidationError(f"{nome}: arquivo ausente ou vazio")
    contagens = {
        "refseq_proteins": _contar_fasta(reference_path("refseq_proteins", destino)),
        "refseq_rna": _contar_fasta(reference_path("refseq_rna", destino)),
        "nm_cds_positions": _contar_linhas(reference_path("nm_cds_positions", destino), cabecalho=True),
        "nm_np": _contar_linhas(reference_path("nm_np", destino), cabecalho=False),
    }
    conn = sqlite3.connect(reference_path("id_mappings", destino))
    try:
        if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise ReferenceValidationError("id_mappings: integrity_check falhou")
        contagens["gene_symbols"] = conn.execute("SELECT COUNT(*) FROM gene_symbols").fetchone()[0]
        contagens["id_mapping"] = conn.execute("SELECT COUNT(*) FROM id_mapping").fetchone()[0]
    except sqlite3.Error as e:
        raise ReferenceValidationError(f"id_mappings: {e}") from e
    finally:
        conn.close()
    return contagens


def ler_manifesto(base=None):
    try:
        with open(os.path.join(base or REFERENCE_DIR, MANIFEST_FILE)) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def validar(contagens: dict, anterior, force: bool = False) -> None:
    problemas = [f"{nome}: {contagens.get(nome, 0)} < minimo {minimo}"
                 for nome, minimo in MINIMOS.items() if contagens.get(nome, 0) < minimo]
    if anterior and not force:
        for nome, antes in (anterior.get("counts") or {}).items():
            if antes and contagens.get(nome, 0) < antes * (1 - QUEDA_MAXIMA):
                problemas.append(f"{nome}: {contagens.get(nome, 0)} caiu mais de {QUEDA_MAXIMA:.0%} (antes {antes})")
    if problemas:
        raise ReferenceValidationError("; ".join(problemas))


def _sha256(caminho: str) -> str:
    h = hashlib.sha256()
    with open(caminho, "rb") as f:
        for bloco in iter(lambda: f.read(1 << 20), b""):
            h.update(bloco)
    return h.hexdigest()


def publicar(staging: str, release: str, contagens: dict) -> None:
    """Guarda o conjunto atual em .previous e troca cada arquivo por rename atomico"""
    manifesto = {
        "release": release,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "counts": contagens,
        "sha256": {nome: _sha256(reference_path(nome, staging)) for nome in REFERENCE_FILES},
    }
    with open(os.path.join(staging, MANIFEST_FILE), "w") as f:
        json.dump(manifesto, f, indent=2)

    # Uma unica versao anterior preservada, para nao duplicar gigabytes a cada rebuild
    shutil.rmtree(PREVIOUS_DIR, ignore_errors=True)
    os.makedirs(PREVIOUS_DIR)
    for arquivo in list(REFERENCE_FILES.values()) + [MANIFEST_FILE]:
        atual = os.path.join(REFERENCE_DIR, arquivo)
        if os.path.exists(atual):
            # Hard link preserva o conteudo antigo sem copiar e sem deixar o arquivo publicado ausente
            try:
                os.link(atual, os.path.join(PREVIOUS_DIR, arquivo))
            except OSError:
                shutil.copy2(atual, os.path.join(PREVIOUS_DIR, arquivo))

    # Consumidores pausados durante a troca; manifesto por ultimo, so depois de todos os arquivos
    marca = os.path.join(REFERENCE_DIR, PUBLISHING_FLAG)
    with open(marca, "w") as f:
        f.write(release)
    trocados = []
    try:
        with open(os.path.join(REFERENCE_DIR, READ_LOCK_FILE), "a") as leitura:
            _esperar_leitores(leitura, marca)
            try:
                for arquivo in list(REFERENCE_FILES.values()) + [MANIFEST_FILE]:
                    os.replace(os.path.join(staging, arquivo), os.path.join(REFERENCE_DIR, arquivo))
                    trocados.append(arquivo)
            except Exception:
                if not _restaurar_anteriores(trocados):
                    # Conjunto misto continua pausado ate uma publicacao completa
                    with open(os.path.join(REFERENCE_DIR, INCONSISTENT_FLAG), "w") as f:
                        f.write(release)
                    logging.error("Restauracao incompleta: referencias marcadas como inconsistentes")
                raise
            finally:
                fcntl.flock(leitura, fcntl.LOCK_UN)
        try:
            os.remove(os.path.join(REFERENCE_DIR, INCONSISTENT_FLAG))
        except OSError:
            pass
    finally:
        try:
            os.remove(marca)
        except OSError:
            pass


def _esperar_leitores(leitura, marca: str) -> None:
    """Trava exclusiva depois que os Jobs em andamento terminam de ler as referencias

    A marca e renovada enquanto espera para nao expirar e liberar trabalho novo
    """
    while True:
        try:
            fcntl.flock(leitura, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            os.utime(marca)
            time.sleep(1)


def _restaurar_anteriores(trocados: list) -> bool:
    """Desfaz as trocas ja feitas a partir de .previous; devolve False se algum arquivo ficou misto"""
    completo = True
    for arquivo in reversed(trocados):
        publicado = os.path.join(REFERENCE_DIR, arquivo)
        anterior = os.path.join(PREVIOUS_DIR, arquivo)
        try:
            if os.path.exists(anterior):
                shutil.copy2(anterior, publicado + ".restore")
                os.replace(publicado + ".restore", publicado)
            elif os.path.exists(publicado):
                os.remove(publicado)
            logging.warning("Publicacao desfeita para %s", arquivo)
        except OSError as e:
            logging.error("Nao foi possivel restaurar %s: %s", arquivo, e)
            completo = False
    return completo


def main(force: bool = False) -> int:
    os.makedirs(REFERENCE_DIR, exist_ok=True)
    release = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    # Staging no mesmo sistema de arquivos para que os.replace seja atomico
    staging = os.path.join(REFERENCE_DIR, f".staging-{release}")
    with open(LOCK_FILE, "w") as trava:
        try:
            fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.error("Outro setup de referencias esta em andamento")
            return 2
        os.makedirs(staging)
        try:
            construir(staging)
            compactar_sqlite(reference_path("id_mappings", staging))
            contagens = contar(staging)
            validar(contagens, ler_manifesto(), force=force)
            publicar(staging, release, contagens)
        except Exception as e:
            logging.error("Setup de referencias interrompido, conjunto publicado mantido: %s", e)
            return 1
        finally:
            shutil.rmtree(staging, ignore_errors=True)

    logging.info("Referencias publicadas (release %s): %s", release, contagens)
    return 0


if __name__ == "__main__":
    sys.exit(main(force="--force" in sys.argv[1:]))
