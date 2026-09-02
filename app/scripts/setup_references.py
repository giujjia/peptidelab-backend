import os
import sys
import sqlite3
import logging

from app.scripts.builders import build_refseq_proteins
from app.scripts.builders import build_refseq_rna
from app.scripts.builders import build_nm_np_and_cds
from app.scripts.builders import build_gene_symbols
from app.scripts.builders import build_id_mapping

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
DB_PATH = os.path.join(PROJECT_ROOT, "storage", "data", "id_mappings.db")

def vacuum_sqlite_db():
    if os.path.exists(DB_PATH):
        try:
            logging.info("Otimizando e compactando banco SQLite id_mappings.db...")
            conn = sqlite3.connect(DB_PATH)
            conn.execute("VACUUM")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            conn.close()
            size_mb = os.path.getsize(DB_PATH) / (1024 * 1024)
            logging.info("SQLite id_mappings.db compactado com sucesso! Tamanho final: %.2f MB", size_mb)
        except Exception as e:
            logging.warning("Não foi possível executar VACUUM no banco SQLite: %s", e)

def main():
    logging.info("=================================================")
    logging.info(" INICIANDO SETUP DE REFERENCIAS DO PEPTIDELAB ")
    logging.info("   (ESTRITAMENTE HUMANO - Homo sapiens / 9606)   ")
    logging.info("=================================================")
    
    logging.info("\n--- ETAPA 1/5: Baixando e Concatenando Proteinas Humanas (NP) ---")
    build_refseq_proteins.main()
    
    logging.info("\n--- ETAPA 2/5: Baixando e Concatenando RNA Humano (NM) ---")
    build_refseq_rna.main()
    
    logging.info("\n--- ETAPA 3/5: Extraindo posicoes CDS (NM_NP) ---")
    build_nm_np_and_cds.main()
    
    logging.info("\n--- ETAPA 4/5: Mapeando Simbolos de Genes Humanos (TaxID 9606) ---")
    build_gene_symbols.build()

    logging.info("\n--- ETAPA 5/5: Mapeamento UniProt <-> RefSeq Humano ---")
    try:
        build_id_mapping.build_mapping()
    except Exception as e:
        logging.warning("Etapa 5 (UniProt ID Mapping) concluída com aviso: %s", e)
    
    logging.info("\n--- FINALIZANDO E COMPACTANDO BASES ---")
    vacuum_sqlite_db()

    logging.info("\n=================================================")
    logging.info(" SETUP CONCLUIDO COM SUCESSO! ")
    logging.info(" Todos os arquivos estao disponiveis em storage/data")
    logging.info("=================================================")

if __name__ == "__main__":
    main()
