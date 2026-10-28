import os
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_storage_sprint4"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["JWT_SECRET"] = "mock-secret-for-jwt-testing-12345"

import sys
import shutil
import unittest
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from auth_helpers import token_com_sessao  # noqa: E402
from app.main import app
from app.core.database import Base, get_db
from app.models.user import User
from app.models.job import Job
from app.core.config import settings
from app.auth.security import get_password_hash, create_access_token

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = sessionmaker(
    test_engine, class_=AsyncSession, expire_on_commit=False
)

class TestSprint4(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            
        self.client = TestClient(app)
        
        async def override_get_db():
            async with TestSessionLocal() as session:
                yield session
        app.dependency_overrides[get_db] = override_get_db

        # Cria usuario para autenticacao
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            self.test_user = User(email="s4@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            db.add(self.test_user)
            await db.commit()
            await db.refresh(self.test_user)

        self.token = await token_com_sessao(TestSessionLocal, self.test_user.id)
        self.headers = {"Authorization": f"Bearer {self.token}"}

    async def asyncTearDown(self):
        app.dependency_overrides.clear()
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        if os.path.exists(TEST_STORAGE):
            shutil.rmtree(TEST_STORAGE)

    async def test_cota_armazenamento_e_exclusao(self):
        # Cota baixa: o arquivo de 100 bytes estoura; a entrada nova de 13 bytes com reserva 3x (52) cabe (C18)
        settings.USER_STORAGE_QUOTA = 60

        # Criar arquivo dummy
        dummy_file = os.path.join(TEST_STORAGE, "large_output.txt")
        with open(dummy_file, "w") as f:
            f.write("A" * 100) # 100 bytes

        async with TestSessionLocal() as db:
            job = Job(
                user_id=self.test_user.id,
                mutation_type="missense",
                input_mode="text",
                status="COMPLETED",
                output_fasta_path=dummy_file
            )
            db.add(job)
            await db.commit()
            await db.refresh(job)
            job_id = job.id

        # Submeter novo Job deve falhar por cota estourada
        response = self.client.post(
            "/api/v1/jobs/",
            headers=self.headers,
            data={"mutation_type": "missense", "input_mode": "text", "input_text": "MOCK_SEQUENCE"}
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Cota de armazenamento excedida", response.json()["detail"])

        # Excluir o job para liberar espaco
        response_del = self.client.delete(f"/api/v1/jobs/{job_id}", headers=self.headers)
        self.assertEqual(response_del.status_code, 200)
        
        # Verificar se arquivo foi apagado
        self.assertFalse(os.path.exists(dummy_file))

        # Submeter novo Job deve funcionar agora
        response_retry = self.client.post(
            "/api/v1/jobs/",
            headers=self.headers,
            data={"mutation_type": "missense", "input_mode": "text", "input_text": "MOCK_SEQUENCE"}
        )
        self.assertEqual(response_retry.status_code, 201)

    async def test_sessions_sqlite_cache_e_ttl(self):
        from app.services.analysis_session import (
            criar_sessao, obter_sessao, remover_sessao, limpar_sessoes_expiradas, SESSIONS_DIR
        )

        df = pd.DataFrame({"col1": [1, 2], "col2": [3, 4]})
        session = criar_sessao({"sheet1": df})
        session_id = session.session_id

        # Verificar se arquivo SQLite foi criado
        db_path = os.path.join(SESSIONS_DIR, f"{session_id}.db")
        self.assertTrue(os.path.exists(db_path))

        # Recuperar sessao e validar dados
        session_rec = obter_sessao(session_id)
        self.assertIsNotNone(session_rec)
        self.assertIn("sheet1", session_rec.sheets)
        df_rec = session_rec.sheets["sheet1"]
        self.assertEqual(df_rec.iloc[0]["col1"], 1)

        # Alterar metadata
        session_rec.column_mapping = {"sheet1": {"col1": "locus"}}
        self.assertEqual(session_rec.column_mapping["sheet1"]["col1"], "locus")

        # Modificar last_accessed_at para forcar expiracao pelo TTL
        session_rec.last_accessed_at = session_rec.last_accessed_at - 2000

        # Limpar expiradas e validar delecao do arquivo
        limpar_sessoes_expiradas()
        self.assertFalse(os.path.exists(db_path))
        self.assertIsNone(obter_sessao(session_id))

if __name__ == "__main__":
    unittest.main()
