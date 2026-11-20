import os
import gzip
import sqlite3
import logging
import urllib.request
from typing import List, Tuple

# Conexao parada nao trava o setup para sempre; o download continua enquanto chegam dados
NETWORK_TIMEOUT = 120

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))

URL = "https://ftp.ncbi.nlm.nih.gov/gene/DATA/gene2refseq.gz"
DB_PATH = os.path.join(PROJECT_ROOT, "storage", "data", "id_mappings.db")
BATCH_SIZE = 100000

logger = logging.getLogger(__name__)

def configurar_banco() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS gene_symbols (
            accession TEXT PRIMARY KEY,
            accession_base TEXT NOT NULL,
            symbol TEXT NOT NULL
        )
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_gene_symbols_accession_base ON gene_symbols(accession_base)")
    cursor.execute("PRAGMA synchronous = OFF")
    cursor.execute("PRAGMA journal_mode = MEMORY")
    cursor.execute("PRAGMA temp_store = MEMORY")
    conn.commit()
    return conn

def validar_cabecalho(linha: str) -> None:
    partes = linha.split("\t")
    if len(partes) < 16:
        raise ValueError("Cabecalho do arquivo invalido")
    if partes[0] != "#tax_id" or partes[3] != "RNA_nucleotide_accession.version" or partes[5] != "protein_accession.version" or partes[15] != "Symbol":
        raise ValueError("Estrutura de colunas do gene2refseq mudou")

def build() -> None:
    logger.info("Configurando banco de dados para gene_symbols...")
    conn = configurar_banco()
    cursor = conn.cursor()
    
    logger.info("Iniciando download e processamento de gene2refseq.gz...")
    req = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0 (Bioinformatics Pipeline)"})
    
    buffer: List[Tuple[str, str, str]] = []
    linhas_processadas = 0
    linhas_salvas = 0
    
    try:
        with urllib.request.urlopen(req, timeout=NETWORK_TIMEOUT) as response:
            with gzip.GzipFile(fileobj=response, mode="rb") as gz_file:
                cabecalho_validado = False
                for line in gz_file:
                    try:
                        decoded_line = line.decode("utf-8").strip()
                    except UnicodeDecodeError:
                        continue
                    
                    if not decoded_line or decoded_line.startswith("##"):
                        continue
                    
                    if decoded_line.startswith("#tax_id"):
                        validar_cabecalho(decoded_line)
                        cabecalho_validado = True
                        continue
                    
                    if not cabecalho_validado:
                        raise ValueError("Cabecalho nao encontrado no arquivo")
                    
                    partes = decoded_line.split("\t")
                    if len(partes) < 16:
                        continue
                    
                    tax_id = partes[0]
                    if tax_id != "9606":
                        continue
                    
                    rna_acc = partes[3]
                    prot_acc = partes[5]
                    symbol = partes[15]
                    
                    if symbol == "-" or not symbol:
                        continue
                    
                    if rna_acc != "-" and rna_acc.startswith("NM_"):
                        base = rna_acc.split(".")[0]
                        buffer.append((rna_acc, base, symbol))
                    
                    if prot_acc != "-" and prot_acc.startswith("NP_"):
                        base = prot_acc.split(".")[0]
                        buffer.append((prot_acc, base, symbol))
                    
                    linhas_processadas += 1
                    
                    if len(buffer) >= BATCH_SIZE:
                        cursor.executemany("INSERT OR IGNORE INTO gene_symbols (accession, accession_base, symbol) VALUES (?, ?, ?)", buffer)
                        conn.commit()
                        linhas_salvas += len(buffer)
                        buffer.clear()
                        logger.info(f"Processadas: {linhas_processadas} linhas de humano. Mapeamentos: {linhas_salvas}")
                
                if buffer:
                    cursor.executemany("INSERT OR IGNORE INTO gene_symbols (accession, accession_base, symbol) VALUES (?, ?, ?)", buffer)
                    conn.commit()
                    linhas_salvas += len(buffer)
                    buffer.clear()
        
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA journal_mode = WAL")
        logger.info(f"Mapeamento de gene_symbols concluido: {linhas_salvas} registros salvos")
        
    except Exception as e:
        logger.error(f"Erro critico no stream do gene2refseq: {e}")
        conn.rollback()
        raise e
    finally:
        conn.close()

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
    build()
