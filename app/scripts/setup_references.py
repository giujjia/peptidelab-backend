import logging
import sys

from app.scripts.builders import build_refseq_proteins
from app.scripts.builders import build_refseq_rna
from app.scripts.builders import build_nm_np_and_cds
from app.scripts.builders import build_gene_symbols

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)

def main():
    logging.info("=================================================")
    logging.info(" INICIANDO SETUP DE REFERENCIAS DO PEPTIDELAB ")
    logging.info("=================================================")
    
    logging.info("\n--- ETAPA 1/4: Baixando e Concatenando Proteinas (NP) ---")
    build_refseq_proteins.main()
    
    logging.info("\n--- ETAPA 2/4: Baixando e Concatenando RNA (NM) ---")
    build_refseq_rna.main()
    
    logging.info("\n--- ETAPA 3/4: Extraindo posicoes CDS (NM_NP) ---")
    build_nm_np_and_cds.main()
    
    logging.info("\n--- ETAPA 4/4: Mapeando Simbolos de Genes locais ---")
    build_gene_symbols.build()
    
    logging.info("\n=================================================")
    logging.info(" SETUP CONCLUIDO COM SUCESSO! ")
    logging.info(" Todos os arquivos estao disponiveis em /app/storage/data")
    logging.info("=================================================")

if __name__ == "__main__":
    main()

