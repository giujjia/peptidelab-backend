import os
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_storage_sprint3"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["JWT_SECRET"] = "mock-secret-for-jwt-testing-12345"

import sys
import unittest
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app
from app.core.database import Base, get_db
from app.models.user import User
from app.models.job import Job
from app.auth.security import get_password_hash

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = sessionmaker(
    test_engine, class_=AsyncSession, expire_on_commit=False
)

class TestSprint3(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            
        self.client = TestClient(app)
        
        async def override_get_db():
            async with TestSessionLocal() as session:
                yield session
        app.dependency_overrides[get_db] = override_get_db

    async def asyncTearDown(self):
        app.dependency_overrides.clear()
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        import shutil
        if os.path.exists(TEST_STORAGE):
            shutil.rmtree(TEST_STORAGE)

    async def test_registro_usuario(self):
        # Validar criacao de usuario e hash de senha
        response = self.client.post(
            "/api/v1/auth/register",
            json={"email": "teste@peptidelab.com", "password": "senha123"}
        )
        self.assertEqual(response.status_code, 201)
        data = response.json()
        self.assertEqual(data["email"], "teste@peptidelab.com")
        self.assertIsNotNone(data["id"])

        # Validar rejeicao de duplicado
        response2 = self.client.post(
            "/api/v1/auth/register",
            json={"email": "teste@peptidelab.com", "password": "senha456"}
        )
        self.assertEqual(response2.status_code, 400)

    async def test_login_usuario(self):
        # Criar usuario de teste
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            user = User(email="login@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            db.add(user)
            await db.commit()

        # Login correto
        response = self.client.post(
            "/api/v1/auth/login",
            json={"email": "login@peptidelab.com", "password": "senha123"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("access_token", data)

        # Login incorreto
        response2 = self.client.post(
            "/api/v1/auth/login",
            json={"email": "login@peptidelab.com", "password": "senha_errada"}
        )
        self.assertEqual(response2.status_code, 401)

    async def test_acesso_rota_protegida(self):
        # Criar usuario de teste
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            user = User(email="protegida@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            db.add(user)
            await db.commit()
            await db.refresh(user)

        # Obter token
        response_login = self.client.post(
            "/api/v1/auth/login",
            json={"email": "protegida@peptidelab.com", "password": "senha123"}
        )
        token = response_login.json()["access_token"]

        # Acessar rota com token valido
        headers = {"Authorization": f"Bearer {token}"}
        response_route = self.client.get("/api/v1/protected", headers=headers)
        self.assertEqual(response_route.status_code, 200)

        # Acessar rota sem token
        response_unauth = self.client.get("/api/v1/protected")
        self.assertEqual(response_unauth.status_code, 401)

    async def test_soft_delete_conta(self):
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            user = User(email="deletar@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            db.add(user)
            await db.commit()
            await db.refresh(user)

        # Obter token
        response_login = self.client.post(
            "/api/v1/auth/login",
            json={"email": "deletar@peptidelab.com", "password": "senha123"}
        )
        token = response_login.json()["access_token"]

        # Deletar conta
        headers = {"Authorization": f"Bearer {token}"}
        response_delete = self.client.delete("/api/v1/auth/account", headers=headers)
        self.assertEqual(response_delete.status_code, 200)

        # Validar no banco se soft-delete foi aplicado
        async with TestSessionLocal() as db:
            from sqlalchemy import select
            res = await db.execute(select(User).where(User.email == "deletar@peptidelab.com"))
            db_user = res.scalars().first()
            self.assertIsNotNone(db_user.deleted_at)
            self.assertFalse(db_user.active_status)

        # Acesso subsequente deve falhar
        response_retry = self.client.get("/api/v1/protected", headers=headers)
        self.assertEqual(response_retry.status_code, 401)

    async def test_expurgo_fisico_celery(self):
        from app.worker.maintenance import run_purge_deleted_accounts
        
        # Criar arquivos dummy
        dummy_file = "dummy_output.txt"
        with open(dummy_file, "w") as f:
            f.write("dados de teste")
            
        self.assertTrue(os.path.exists(dummy_file))

        # Registrar usuario com soft delete de 61 dias atras e job associado
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            user = User(
                email="expurgo@peptidelab.com",
                hashed_password=hash_senha,
                deleted_at=datetime.utcnow() - timedelta(days=61),
                active_status=False
            )
            db.add(user)
            await db.commit()
            await db.refresh(user)

            job = Job(
                user_id=user.id,
                mutation_type="missense",
                input_mode="text",
                status="COMPLETED",
                output_fasta_path=dummy_file
            )
            db.add(job)
            await db.commit()

        from unittest.mock import patch
        with patch("app.worker.maintenance.SyncSessionLocal") as mock_sync_session:
            from sqlalchemy.orm import sessionmaker
            from sqlalchemy import create_engine
            
            # Inicia banco sincrono do teste
            sync_engine = create_engine("sqlite:///test_sync.db")
            Base.metadata.create_all(sync_engine)
            
            SyncSession = sessionmaker(bind=sync_engine)
            mock_sync_session.return_value = SyncSession()
            
            # Salva dados no banco sincrono
            with SyncSession() as s_db:
                s_user = User(
                    id=user.id,
                    email="expurgo@peptidelab.com",
                    hashed_password=hash_senha,
                    deleted_at=datetime.utcnow() - timedelta(days=61),
                    active_status=False
                )
                s_job = Job(
                    user_id=user.id,
                    mutation_type="missense",
                    input_mode="text",
                    status="COMPLETED",
                    output_fasta_path=dummy_file
                )
                s_db.add(s_user)
                s_db.add(s_job)
                s_db.commit()

            # Executar a task de expurgo
            run_purge_deleted_accounts()

            # Validar se o arquivo foi deletado do disco
            self.assertFalse(os.path.exists(dummy_file))

            # Validar no banco sincrono se foram removidos
            with SyncSession() as s_db:
                from sqlalchemy import select
                u_res = s_db.execute(select(User).where(User.email == "expurgo@peptidelab.com")).scalars().first()
                j_res = s_db.execute(select(Job).where(Job.user_id == user.id)).scalars().first()
                self.assertIsNone(u_res)
                self.assertIsNone(j_res)

            # Limpar o arquivo sqlite sincrono do teste
            sync_engine.dispose()
            if os.path.exists("test_sync.db"):
                os.remove("test_sync.db")

        if os.path.exists(dummy_file):
            os.remove(dummy_file)

    async def test_reativacao_automatica_no_login(self):
        # Criar usuario inativo/deletado
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            user = User(
                email="reativar@peptidelab.com",
                hashed_password=hash_senha,
                deleted_at=datetime.utcnow(),
                active_status=False,
                is_verified=True
            )
            db.add(user)
            await db.commit()

        # Fazer login correto
        response = self.client.post(
            "/api/v1/auth/login",
            json={"email": "reativar@peptidelab.com", "password": "senha123"}
        )
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("access_token", data)

        # Verificar se o usuario foi reativado no banco
        async with TestSessionLocal() as db:
            from sqlalchemy import select
            res = await db.execute(select(User).where(User.email == "reativar@peptidelab.com"))
            db_user = res.scalars().first()
            self.assertIsNone(db_user.deleted_at)
            self.assertTrue(db_user.active_status)

if __name__ == "__main__":
    unittest.main()
