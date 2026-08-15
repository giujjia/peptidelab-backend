import os
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_uploads"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["JWT_SECRET"] = "mock_secret_key_1234567890_super_secret_32bytes"

import sys
import unittest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient
from fastapi import UploadFile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app
from app.core.config import settings

class TestSprint2(unittest.IsolatedAsyncioTestCase):

    @classmethod
    def tearDownClass(cls):
        import shutil
        if os.path.exists(TEST_STORAGE):
            shutil.rmtree(TEST_STORAGE)

    def setUp(self):
        self.client = TestClient(app)

    def test_documentacao_swagger(self):
        response = self.client.get("/docs")
        self.assertEqual(response.status_code, 200)
        
        response = self.client.get("/openapi.json")
        self.assertEqual(response.status_code, 200)

    async def test_upload_tamanho_excedido(self):
        from app.services.storage import save_upload_file
        
        # Simular leitura de chunks totalizando mais de 10MB
        mock_file = MagicMock(spec=UploadFile)
        mock_file.filename = "teste.txt"
        mock_file.content_type = "text/plain"
        mock_file.read.side_effect = [b"A" * (1024 * 1024)] * 11
        
        with self.assertRaises(ValueError) as ctx:
            await save_upload_file(mock_file)
        self.assertIn("excede o limite maximo de 10MB", str(ctx.exception))

    async def test_upload_extensao_proibida(self):
        from app.services.storage import save_upload_file
        
        # Validar rejeicao de script potencialmente perigoso
        mock_file = MagicMock(spec=UploadFile)
        mock_file.filename = "hack.sh"
        mock_file.content_type = "text/plain"
        
        with self.assertRaises(ValueError) as ctx:
            await save_upload_file(mock_file)
        self.assertIn("Extensao de arquivo nao permitida", str(ctx.exception))

    async def test_upload_mime_invalido(self):
        from app.services.storage import save_upload_file
        
        # Validar rejeicao de tipo mime proibido
        mock_file = MagicMock(spec=UploadFile)
        mock_file.filename = "dados.csv"
        mock_file.content_type = "application/x-executable"
        
        with self.assertRaises(ValueError) as ctx:
            await save_upload_file(mock_file)
        self.assertIn("Tipo MIME nao permitido", str(ctx.exception))

    async def test_rate_limiter_bloqueio(self):
        from app.core.rate_limiter import rate_limiter
        from fastapi import HTTPException
        
        mock_request = MagicMock()
        mock_request.client.host = "127.0.0.2"
        mock_request.url.path = "/api/v1/jobs"
        
        dependency = rate_limiter(limite=5, janela=60)
        for _ in range(5):
            await dependency(mock_request)
            
        with self.assertRaises(HTTPException) as ctx:
            await dependency(mock_request)
        self.assertEqual(ctx.exception.status_code, 429)

if __name__ == "__main__":
    unittest.main()
