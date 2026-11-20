import os
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_storage_sprint1"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["JWT_SECRET"] = "mock_secret_key_1234567890_super_secret_32bytes"

import sys
import time
import unittest
import sqlite3
from unittest.mock import MagicMock, patch

import app.worker.job_runner

DB_TEST_PATH = os.path.join(os.path.dirname(__file__), "test_id_mappings.db")

class TestSprint1(unittest.IsolatedAsyncioTestCase):

    @classmethod
    def setUpClass(cls):
        # Configurar banco de teste temporario
        cls.conn = sqlite3.connect(DB_TEST_PATH)
        cursor = cls.conn.cursor()
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS gene_symbols (
                accession TEXT PRIMARY KEY,
                accession_base TEXT NOT NULL,
                symbol TEXT NOT NULL
            )
        """)
        cursor.execute("CREATE INDEX IF NOT EXISTS idx_gene_symbols_accession_base ON gene_symbols(accession_base)")
        cursor.execute("INSERT OR REPLACE INTO gene_symbols VALUES ('NP_123456.1', 'NP_123456', 'TP53')")
        cursor.execute("INSERT OR REPLACE INTO gene_symbols VALUES ('NM_987654.2', 'NM_987654', 'BRCA1')")
        cls.conn.commit()
        cls.conn.close()

    @classmethod
    def tearDownClass(cls):
        # Excluir arquivo do banco de teste
        if os.path.exists(DB_TEST_PATH):
            os.remove(DB_TEST_PATH)
        import shutil
        if os.path.exists(TEST_STORAGE):
            shutil.rmtree(TEST_STORAGE)

    @patch("app.services.gene_lookup.DB_PATH", DB_TEST_PATH)
    def test_busca_gene_exata(self):
        from app.services.gene_lookup import lookup_gene_symbols_batch
        # Validar retorno com chave completa contendo versao
        simbolo = lookup_gene_symbols_batch(["NP_123456.1"])["NP_123456.1"]
        self.assertEqual(simbolo, "TP53")

    @patch("app.services.gene_lookup.DB_PATH", DB_TEST_PATH)
    def test_busca_gene_base(self):
        from app.services.gene_lookup import lookup_gene_symbols_batch
        # Validar fallback para coluna accession_base sem versao
        simbolo = lookup_gene_symbols_batch(["NP_123456"])["NP_123456"]
        self.assertEqual(simbolo, "TP53")

    @patch("app.services.gene_lookup.DB_PATH", DB_TEST_PATH)
    def test_busca_gene_ausente(self):
        from app.services.gene_lookup import lookup_gene_symbols_batch
        # Validar comportamento para id inexistente
        simbolo = lookup_gene_symbols_batch(["NP_000000"])["NP_000000"]
        self.assertEqual(simbolo, "N/A")

    @patch("app.services.gene_lookup.DB_PATH", DB_TEST_PATH)
    def test_mapeamento_locci_multiplo(self):
        from app.services.gene_lookup import lookup_gene_symbols_batch
        # Validar juncao de multiplos locus em string unica
        result = lookup_gene_symbols_batch(["NP_123456.1|NM_987654.2"])["NP_123456.1|NM_987654.2"]
        self.assertEqual(result, "TP53, BRCA1")

    def test_ttl_atividade_sessao(self):
        from app.services.analysis_session import criar_sessao, obter_sessao, remover_sessao, SESSION_TTL
        sessao = criar_sessao({})
        session_id = sessao.session_id
        self.assertIsNotNone(obter_sessao(session_id))
        
        # Simular avanco do tempo de inatividade
        sessao.last_accessed_at = time.time() - (SESSION_TTL + 5)
        self.assertIsNone(obter_sessao(session_id))
        remover_sessao(session_id)

    @patch("app.worker.job_runner.SyncSessionLocal")
    @patch("app.worker.job_runner.process_missense")
    @patch("os.path.exists")
    @patch("os.remove")
    def test_remover_arquivo_temporario_tasks(self, mock_remove, mock_exists, mock_process, mock_db_session):
        from app.worker.job_runner import run_job_by_id
        from app.models.job import Job
        from app.schemas.job import MutationType
        
        mock_db = MagicMock()
        mock_db_session.return_value.__enter__.return_value = mock_db
        
        job = Job()
        job.id = "test-uuid"
        job.input_mode = "text"
        job.input_text = "exemplo"
        job.mutation_type = MutationType.missense
        job.file_url = None
        mock_db.get.return_value = job
        mock_exists.side_effect = lambda path: True if "_input.txt" in path else False
        
        with patch("builtins.open", unittest.mock.mock_open()):
            run_job_by_id("test-uuid")
            
        # Validar chamada de remocao do arquivo temporario
        mock_remove.assert_called_once()
        args, _ = mock_remove.call_args
        self.assertTrue("test-uuid_input.txt" in args[0])

if __name__ == "__main__":
    unittest.main()
