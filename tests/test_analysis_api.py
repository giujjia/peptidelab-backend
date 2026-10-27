import os
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_storage_sprint3"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///:memory:"
os.environ["JWT_SECRET"] = "mock-secret-for-jwt-testing-12345"

import sys
import uuid
import unittest
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from auth_helpers import token_com_sessao  # noqa: E402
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
        os.makedirs(TEST_STORAGE, exist_ok=True)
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
        
        # Arquivo dentro do storage: o expurgo so remove caminhos das raizes permitidas (C16, I24)
        dummy_dir = os.path.join(os.environ["TEST_STORAGE_PATH"], "outputs")
        os.makedirs(dummy_dir, exist_ok=True)
        dummy_file = os.path.join(dummy_dir, "dummy_output.txt")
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
            sync_engine = create_engine(f"sqlite:///{os.path.join(os.path.dirname(os.environ['TEST_STORAGE_PATH']), 'expurgo_sync.db')}")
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
            caminho_sync = sync_engine.url.database
            if caminho_sync and os.path.exists(caminho_sync):
                os.remove(caminho_sync)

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

    async def test_analysis_guest_mode_e_rotas_autenticadas(self):
        # 1. Carregar exemplo sem autenticacao (Modo Guest) -> 200 OK
        resp_example = self.client.post("/api/v1/analysis/load-example")
        self.assertEqual(resp_example.status_code, 200)
        data_ex = resp_example.json()
        self.assertIn("session_id", data_ex)
        session_id = data_ex["session_id"]

        # 2. Acessar sheet sem autenticacao -> 200 OK
        first_sheet = list(data_ex["sheets"].keys())[0]
        resp_sheet = self.client.get(f"/api/v1/analysis/sheet/{session_id}/{first_sheet}")
        self.assertEqual(resp_sheet.status_code, 200)

        # 3. Rota /jobs sem autenticacao -> 200 OK com lista vazia (permite carregamento da tela para visitantes)
        resp_jobs = self.client.get("/api/v1/analysis/jobs")
        self.assertEqual(resp_jobs.status_code, 200)
        self.assertEqual(resp_jobs.json(), [])

        # 4. Rota /connect-job sem autenticacao -> 401 Unauthorized (obriga login)
        resp_connect = self.client.post(
            "/api/v1/analysis/connect-job",
            json={"session_id": session_id, "job_id": "00000000-0000-0000-0000-000000000000"}
        )
        self.assertEqual(resp_connect.status_code, 401)

    async def test_analysis_idor_bloqueia_acesso_anonimo_e_terceiros(self):
        # 1. Cria usuário A e usuário B
        from app.auth.security import create_access_token
        async with TestSessionLocal() as db:
            user_a = User(email="usera_idor@peptidelab.com", hashed_password="pwd", is_verified=True)
            user_b = User(email="userb_idor@peptidelab.com", hashed_password="pwd", is_verified=True)
            db.add_all([user_a, user_b])
            await db.commit()
            await db.refresh(user_a)
            await db.refresh(user_b)
            uid_a = str(user_a.id)
            uid_b = str(user_b.id)

        token_a = await token_com_sessao(TestSessionLocal, uid_a)
        token_b = await token_com_sessao(TestSessionLocal, uid_b)

        # 2. Usuário A carrega dados (cria sessão pertencente ao Usuário A)
        resp_load = self.client.post(
            "/api/v1/analysis/load-example",
            headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(resp_load.status_code, 200)
        session_id = resp_load.json()["session_id"]
        first_sheet = list(resp_load.json()["sheets"].keys())[0]

        # 3. Usuário A (dono) consegue ler a sheet -> 200
        resp_owner = self.client.get(
            f"/api/v1/analysis/sheet/{session_id}/{first_sheet}",
            headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(resp_owner.status_code, 200)

        # 4. Requisição Anônima tentando ler a sessão do Usuário A -> 404
        resp_anon = self.client.get(f"/api/v1/analysis/sheet/{session_id}/{first_sheet}")
        self.assertEqual(resp_anon.status_code, 404)

        # 5. Usuário B tentando ler a sessão do Usuário A -> 404
        resp_user_b = self.client.get(
            f"/api/v1/analysis/sheet/{session_id}/{first_sheet}",
            headers={"Authorization": f"Bearer {token_b}"}
        )
        self.assertEqual(resp_user_b.status_code, 404)

    async def test_task_id_mapping_and_compare_authorization(self):
        # 1. Cria usuário A e usuário B
        from app.auth.security import create_access_token
        async with TestSessionLocal() as db:
            user_a = User(email="task_auth_a@peptidelab.com", hashed_password="pwd", is_verified=True)
            user_b = User(email="task_auth_b@peptidelab.com", hashed_password="pwd", is_verified=True)
            db.add_all([user_a, user_b])
            await db.commit()
            await db.refresh(user_a)
            await db.refresh(user_b)
            uid_a = str(user_a.id)
            uid_b = str(user_b.id)

        token_a = await token_com_sessao(TestSessionLocal, uid_a)
        token_b = await token_com_sessao(TestSessionLocal, uid_b)

        # 2. Usuário A cria sessão
        resp_load = self.client.post(
            "/api/v1/analysis/load-example",
            headers={"Authorization": f"Bearer {token_a}"}
        )
        session_id = resp_load.json()["session_id"]
        first_sheet = list(resp_load.json()["sheets"].keys())[0]

        # 3. Usuário A inicia ID Mapping
        from app.services.analysis_session import obter_sessao
        sess_obj = obter_sessao(session_id, uid_a)
        df_sheet = sess_obj.sheets.get(first_sheet)
        col_origin = df_sheet.columns[0]

        resp_map = self.client.post(
            "/api/v1/analysis/run-id-mapping",
            json={"session_id": session_id, "sheet_name": first_sheet, "col_origin": col_origin},
            headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(resp_map.status_code, 200)
        task_id = resp_map.json()["task_id"]

        # 4. Usuário A consulta sua task -> 200
        resp_status_a = self.client.get(
            f"/api/v1/analysis/id-mapping-status/{task_id}",
            headers={"Authorization": f"Bearer {token_a}"}
        )
        self.assertEqual(resp_status_a.status_code, 200)

        # 5. Anônimo e Usuário B recebem 404
        resp_anon = self.client.get(f"/api/v1/analysis/id-mapping-status/{task_id}")
        self.assertEqual(resp_anon.status_code, 404)

        resp_status_b = self.client.get(
            f"/api/v1/analysis/id-mapping-status/{task_id}",
            headers={"Authorization": f"Bearer {token_b}"}
        )
        self.assertEqual(resp_status_b.status_code, 404)

    async def test_listar_tasks_e_carregar_job_session(self):
        from app.auth.security import create_access_token
        from app.models.async_task import AsyncTask
        import tempfile

        # 1. Cria usuário e job com arquivo dbpepmutref
        job_id = uuid.uuid4()
        temp_tsv = os.path.join(TEST_STORAGE, f"dbpepmutref_{job_id}.tsv")
        with open(temp_tsv, "w") as f:
            f.write("Peptide\tProteinID\tPosition\nACDEF\tNP_001\t10\n")

        async with TestSessionLocal() as db:
            user = User(email="job_session_user@peptidelab.com", hashed_password="pwd", is_verified=True)
            db.add(user)
            await db.commit()
            await db.refresh(user)
            uid = str(user.id)

            job = Job(
                id=job_id,
                user_id=user.id,
                mutation_type="missense",
                input_mode="text",
                status="COMPLETED",
                output_dbpepmutref_path=temp_tsv
            )
            task = AsyncTask(
                id="async-task-test-1",
                task_type="esm",
                session_id="sess-xyz",
                user_id=uid,
                status="done",
                progress=50,
                total=50
            )
            db.add_all([job, task])
            await db.commit()

        token = await token_com_sessao(TestSessionLocal, uid)

        # 2. Testa listagem de tasks
        resp_tasks = self.client.get(
            "/api/v1/analysis/tasks",
            headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(resp_tasks.status_code, 200)
        tasks_data = resp_tasks.json()
        self.assertEqual(len(tasks_data), 1)
        self.assertEqual(tasks_data[0]["id"], "async-task-test-1")
        self.assertEqual(tasks_data[0]["task_type"], "esm")
        self.assertEqual(tasks_data[0]["status"], "done")

        # 3. Testa carregar sessão a partir do job
        resp_load = self.client.post(
            f"/api/v1/analysis/load-job-session/{job_id}",
            headers={"Authorization": f"Bearer {token}"}
        )
        self.assertEqual(resp_load.status_code, 200)
        load_data = resp_load.json()
        self.assertIn("session_id", load_data)
        self.assertIn("missense_peptides", load_data["sheets"])
        self.assertEqual(load_data["connected_job_id"], str(job_id))

    async def test_load_compare_example_e_import_files(self):
        # 1. Carrega exemplo pareado de comparacao (Rodada 1 vs Rodada 2)
        resp_compare = self.client.post("/api/v1/analysis/load-compare-example")
        self.assertEqual(resp_compare.status_code, 200)
        comp_data = resp_compare.json()
        self.assertIn("session_id", comp_data)
        session_id = comp_data["session_id"]
        self.assertIn("r1_scans", comp_data["sheets"])
        self.assertIn("r2_scans", comp_data["sheets"])

        # 2. Testa importação dinâmica de novo arquivo CSV na sessão existente
        csv_content = b"Peptide,Score,Condition\nLTESTPEP,3.5,Treated\n"
        resp_import = self.client.post(
            "/api/v1/analysis/import-files",
            data={"session_id": session_id},
            files=[("files", ("extra_round.csv", csv_content, "text/csv"))]
        )
        self.assertEqual(resp_import.status_code, 200)
        import_data = resp_import.json()
        self.assertIn("extra_round_data", import_data["sheets"])
        self.assertIn("extra_round_data", import_data["new_sheets"])

if __name__ == "__main__":
    unittest.main()



