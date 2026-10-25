import os
import sys
import unittest
import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from sqlalchemy import select, update
from app.main import app
from app.core.database import Base, get_db
from app.models.user import User
from app.services.analysis_session import criar_sessao, obter_sessao, remover_sessao

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = sessionmaker(
    test_engine, class_=AsyncSession, expire_on_commit=False
)

from unittest.mock import patch

class TestSprintF1(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        from app.core.sync_database import sync_engine
        Base.metadata.create_all(sync_engine)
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

    async def test_forgot_password_anti_enumeration(self):
        # 1. Solicita redefinição para e-mail inexistente
        resp = self.client.post(
            "/api/v1/auth/forgot-password",
            json={"email": "nonexistent@peptidelab.com"}
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["message"], "Se houver uma conta associada a este e-mail, enviaremos as instruções de redefinição.")
        self.assertNotIn("token", data)

        # 2. Tentar usar token inexistente para redefinir senha deve falhar
        reset_resp = self.client.post(
            "/api/v1/auth/reset-password",
            json={"token": "fake_token_123", "new_password": "senha_segura_123"}
        )
        self.assertEqual(reset_resp.status_code, 400)
        self.assertIn("Token invalido ou expirado", reset_resp.json()["detail"])

    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_session_ownership_cross_access(self, _mock_email):
        # 1. Registrar Usuário A
        reg_a = self.client.post(
            "/api/v1/auth/register",
            json={"email": "usera@peptidelab.com", "password": "password123"}
        )
        self.assertEqual(reg_a.status_code, 201)

        async with TestSessionLocal() as db:
            await db.execute(update(User).where(User.email == "usera@peptidelab.com").values(is_verified=True))
            await db.commit()
        
        # Login Usuário A
        log_a = self.client.post(
            "/api/v1/auth/login",
            json={"email": "usera@peptidelab.com", "password": "password123"}
        )
        token_a = log_a.json()["access_token"]
        headers_a = {"Authorization": f"Bearer {token_a}"}

        # 2. Registrar Usuário B
        reg_b = self.client.post(
            "/api/v1/auth/register",
            json={"email": "userb@peptidelab.com", "password": "password123"}
        )
        self.assertEqual(reg_b.status_code, 201)

        async with TestSessionLocal() as db:
            await db.execute(update(User).where(User.email == "userb@peptidelab.com").values(is_verified=True))
            await db.commit()

        # Login Usuário B
        log_b = self.client.post(
            "/api/v1/auth/login",
            json={"email": "userb@peptidelab.com", "password": "password123"}
        )
        token_b = log_b.json()["access_token"]
        headers_b = {"Authorization": f"Bearer {token_b}"}

        # 3. Criar sessão para Usuário A (via upload de arquivo mockup)
        # Vamos usar criar_sessao diretamente para simular o estado
        df = pd.DataFrame({"Locus": ["NP_001"], "peptide_sequence": ["PEPTIDE"]})
        session_a = criar_sessao({"sheet1": df}, user_id=str(reg_a.json()["id"]))
        session_id = session_a.session_id

        # 4. Usuário A deve conseguir acessar sua própria sessão
        get_self = self.client.get(f"/api/v1/analysis/sheet/{session_id}/sheet1", headers=headers_a)
        self.assertEqual(get_self.status_code, 200)

        # 5. Usuário B deve receber 404 ao tentar acessar a sessão do Usuário A
        get_cross = self.client.get(f"/api/v1/analysis/sheet/{session_id}/sheet1", headers=headers_b)
        self.assertEqual(get_cross.status_code, 404)
        self.assertEqual(get_cross.json()["detail"], "Sessao nao encontrada")

        # 6. Usuário B deve receber 404 ao tentar deletar a sessão do Usuário A
        del_cross = self.client.delete(f"/api/v1/analysis/session/{session_id}", headers=headers_b)
        self.assertEqual(del_cross.status_code, 404)

        # Limpeza
        remover_sessao(session_id)

    async def test_crossval_classification_threshold_filtering(self):
        from app.services.compare_service import run_cross_validate
        
        df_a = pd.DataFrame({
            "ScanNumber": [101, 102],
            "FileName": ["file1", "file1"],
            "TheProteinLocci": ["NP_001", "NP_002"],
            "PeptideSequence": ["PEPWILD1", "PEPWILD2"],
            "Score": [0.30, 0.30]
        })
        
        df_b = pd.DataFrame({
            "ScanNumber": [101, 102],
            "FileName": ["file1", "file1"],
            "TheProteinLocci": ["NP_001", "NP_002"],
            "PeptideSequence": ["PEPMUT1", "PEPMUT2"],
            "Score": [0.70, 0.98]
        })
        
        session = criar_sessao({"wt": df_a, "var": df_b})
        session_id = session.session_id
        
        from app.models.async_task import AsyncTask
        from app.core.sync_database import SyncSessionLocal
        
        with SyncSessionLocal() as sdb:
            sdb.add(AsyncTask(id="task_tau_50", task_type="crossval", session_id=session_id, status="pending"))
            sdb.add(AsyncTask(id="task_tau_95", task_type="crossval", session_id=session_id, status="pending"))
            sdb.commit()

        try:
            # 1. Executa crossval com tau = 0.50
            run_cross_validate(
                task_id="task_tau_50",
                session_id=session_id,
                sheet_a="wt",
                sheet_b="var",
                join_keys=["ScanNumber", "FileName"],
                score_col_a="Score",
                score_col_b="Score",
                margin_percentage=0.0,
                higher_is_better=True,
                classification_threshold=0.50
            )
            
            res_50 = session.sheets.get("crossval_var")
            self.assertIsNotNone(res_50)
            self.assertEqual(len(res_50), 2)
            
            # 2. Executa crossval com tau = 0.95
            run_cross_validate(
                task_id="task_tau_95",
                session_id=session_id,
                sheet_a="wt",
                sheet_b="var",
                join_keys=["ScanNumber", "FileName"],
                score_col_a="Score",
                score_col_b="Score",
                margin_percentage=0.0,
                higher_is_better=True,
                classification_threshold=0.95
            )
            
            res_95 = session.sheets.get("crossval_var_1")
            self.assertIsNotNone(res_95)
            self.assertEqual(len(res_95), 1)
            self.assertEqual(res_95.iloc[0]["Score_R2"], 0.98)
            
        finally:
            remover_sessao(session_id)

