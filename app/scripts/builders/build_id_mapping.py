import os
import sys
import gzip
import logging
import sqlite3
import urllib.request
from typing import Set

# Conexao parada nao trava o setup para sempre; o download continua enquanto chegam dados
NETWORK_TIMEOUT = 120

URL = "https://ftp.uniprot.org/pub/databases/uniprot/current_release/knowledgebase/idmapping/by_organism/HUMAN_9606_idmapping.dat.gz"
TARGET_DBS: Set[str] = {"RefSeq"}
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(SCRIPT_DIR)))

DB_PATH = os.path.join(PROJECT_ROOT, "storage", "data", "id_mappings.db")
LOG_FILE = os.path.join(PROJECT_ROOT, "storage", "data", "id_mapping_build.log")
BATCH_SIZE = 500000

def setup_logging() -> None:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )

def setup_database() -> sqlite3.Connection:
    logging.info("Configurando banco de dados SQLite...")
    conn = sqlite3.connect(DB_PATH)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS id_mapping (
            uniprot_id TEXT NOT NULL,
            target_db TEXT NOT NULL,
            target_id TEXT NOT NULL
        )
    """)
    # Otimizacoes extremas para inserts em massa no SQLite
    cursor.execute("PRAGMA synchronous = OFF")
    cursor.execute("PRAGMA journal_mode = MEMORY")
    cursor.execute("PRAGMA temp_store = MEMORY")
    conn.commit()
    return conn

def create_indexes(conn: sqlite3.Connection) -> None:
    logging.info("Criando indices (isso pode demorar alguns minutos)...")
    cursor = conn.cursor()
    # Indice principal que usaremos no VLOOKUP: Buscar pelo ID de Origem (ex: NP_XXXX) para achar o UniProt
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_target_id ON id_mapping(target_id)")
    # Indice reverso caso o usuario queira converter de UniProt para RefSeq
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_uniprot_id ON id_mapping(uniprot_id)")
    conn.commit()
    logging.info("Indices criados com sucesso.")

def build_mapping() -> None:
    setup_logging()
    logging.info("Iniciando stream remoto do idmapping.dat.gz (18GB)...")
    
    conn = setup_database()
    cursor = conn.cursor()
    
    # Limpa tabela se já existir para não duplicar dados
    logging.info("Limpando dados antigos...")
    cursor.execute("DELETE FROM id_mapping")
    
    buffer = []
    lines_processed = 0
    lines_saved = 0
    
    try:
        req = urllib.request.Request(URL, headers={'User-Agent': 'Mozilla/5.0 (Bioinformatics Pipeline)'})
        with urllib.request.urlopen(req, timeout=NETWORK_TIMEOUT) as response:
            # GzipFile aceita o stream da response e descompacta na memoria (bloco por bloco)
            with gzip.GzipFile(fileobj=response, mode='rb') as gz_file:
                for line in gz_file:
                    lines_processed += 1
                    
                    try:
                        # Formato padrao: UniProtKB-AC \t ID_type \t ID
                        decoded_line = line.decode('utf-8').strip()
                        parts = decoded_line.split('\t')
                        
                        if len(parts) == 3:
                            uniprot_id, db_type, target_id = parts
                            
                            if db_type in TARGET_DBS:
                                buffer.append((uniprot_id, db_type, target_id))
                                lines_saved += 1
                                
                    except UnicodeDecodeError:
                        continue
                        
                    if len(buffer) >= BATCH_SIZE:
                        cursor.executemany(
                            "INSERT INTO id_mapping (uniprot_id, target_db, target_id) VALUES (?, ?, ?)", 
                            buffer
                        )
                        conn.commit()
                        buffer.clear()
                        logging.info("Progresso: %d milhoes de linhas processadas. %d milhoes salvas no SQLite.", 
                                     lines_processed // 1000000, lines_saved // 1000000)

        # Inserir as ultimas linhas do buffer
        if buffer:
            cursor.executemany(
                "INSERT INTO id_mapping (uniprot_id, target_db, target_id) VALUES (?, ?, ?)", 
                buffer
            )
            conn.commit()
            
        create_indexes(conn)
        
        # Voltar configs seguras para o SQLite apos a importacao
        cursor.execute("PRAGMA synchronous = NORMAL")
        cursor.execute("PRAGMA journal_mode = WAL")
        
        logging.info("SUCESSO! Total processado: %d linhas. Total importado: %d registros.", lines_processed, lines_saved)
        
    except Exception as e:
        logging.error("Erro critico durante o stream: %s", str(e))
        conn.rollback()
        raise
    finally:
        conn.close()

if __name__ == "__main__":
    build_mapping()
