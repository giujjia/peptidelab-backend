import os
import sys
import uuid
import json
import unittest
from unittest.mock import patch, MagicMock
import pandas as pd
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from auth_helpers import token_com_sessao  # noqa: E402
from app.main import app
from app.core.database import Base, get_db
from app.models.user import User
from app.models.async_task import AsyncTask
from app.auth.security import get_password_hash, create_access_token
from app.services.analysis_session import criar_sessao, remover_sessao
from app.services.esm_service import run_esm_analysis, criar_task, _atualizar

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = sessionmaker(test_engine, class_=AsyncSession, expire_on_commit=False)

class TestEsmAsync(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        self.client = TestClient(app)

        async def override_get_db():
            async with TestSessionLocal() as session:
                yield session

        app.dependency_overrides[get_db] = override_get_db

        # Cria usuario para testes autenticados
        hash_senha = get_password_hash("senha123")
        async with TestSessionLocal() as db:
            self.user_a = User(email="usera@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            self.user_b = User(email="userb@peptidelab.com", hashed_password=hash_senha, is_verified=True)
            db.add_all([self.user_a, self.user_b])
            await db.commit()
            await db.refresh(self.user_a)
            await db.refresh(self.user_b)

        self.token_a = await token_com_sessao(TestSessionLocal, self.user_a.id)
        self.headers_a = {"Authorization": f"Bearer {self.token_a}"}

        self.token_b = await token_com_sessao(TestSessionLocal, self.user_b.id)
        self.headers_b = {"Authorization": f"Bearer {self.token_b}"}

    async def asyncTearDown(self):
        app.dependency_overrides.clear()
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

    @patch("app.api.routes.analysis._TORCH_AVAILABLE", True)
    async def test_run_esm1v_anonimo_limite_10_linhas_sucesso(self):
        """Anonimo com 5 linhas deve receber 202 Accepted"""
        df = pd.DataFrame({
            "seq": ["MEEPQSDPSV"] * 5,
            "pos": [1, 2, 3, 4, 5],
            "old_aa": ["M", "E", "E", "P", "Q"],
            "new_aa": ["A", "A", "A", "A", "A"]
        })
        sess = criar_sessao(sheets={"sheet1": df})

        resp = self.client.post("/api/v1/analysis/run-esm1v", json={
            "session_id": sess.session_id,
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old_aa",
            "col_new_aa": "new_aa"
        })

        self.assertEqual(resp.status_code, 202)
        data = resp.json()
        self.assertIn("task_id", data)
        self.assertEqual(data["status"], "pending")
        self.assertEqual(data["total_rows"], 5)
        remover_sessao(sess.session_id)

    @patch("app.api.routes.analysis._TORCH_AVAILABLE", True)
    async def test_run_esm1v_anonimo_acima_10_linhas_bloqueio_403(self):
        """Anonimo com 12 linhas deve ser bloqueado com 403 Forbidden"""
        df = pd.DataFrame({
            "seq": ["MEEPQSDPSV"] * 12,
            "pos": [1] * 12,
            "old_aa": ["M"] * 12,
            "new_aa": ["A"] * 12
        })
        sess = criar_sessao(sheets={"sheet1": df})

        resp = self.client.post("/api/v1/analysis/run-esm1v", json={
            "session_id": sess.session_id,
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old_aa",
            "col_new_aa": "new_aa"
        })

        self.assertEqual(resp.status_code, 403)
        self.assertIn("requer login", resp.json()["detail"])
        remover_sessao(sess.session_id)

    @patch("app.api.routes.analysis._TORCH_AVAILABLE", True)
    async def test_run_esm1v_autenticado_acima_10_linhas_sucesso(self):
        """Usuario logado com 15 linhas deve ser aceito com 202 Accepted"""
        df = pd.DataFrame({
            "seq": ["MEEPQSDPSV"] * 15,
            "pos": [1] * 15,
            "old_aa": ["M"] * 15,
            "new_aa": ["A"] * 15
        })
        sess = criar_sessao(user_id=str(self.user_a.id), sheets={"sheet1": df})

        resp = self.client.post(
            "/api/v1/analysis/run-esm1v",
            headers=self.headers_a,
            json={
                "session_id": sess.session_id,
                "sheet_name": "sheet1",
                "col_sequence": "seq",
                "col_position": "pos",
                "col_old_aa": "old_aa",
                "col_new_aa": "new_aa",
                "notify_email": True
            }
        )

        self.assertEqual(resp.status_code, 202)
        data = resp.json()
        self.assertEqual(data["total_rows"], 15)
        remover_sessao(sess.session_id)

    async def test_task_status_e_autorizacao(self):
        """Task de User A nao pode ser visualizada por User B (404)"""
        async with TestSessionLocal() as db:
            task = AsyncTask(
                id="task-123-a",
                task_type="esm",
                session_id="sess-123",
                user_id=str(self.user_a.id),
                status="running",
                progress=5,
                total=20
            )
            db.add(task)
            await db.commit()

        # User A consulta -> 200
        resp_a = self.client.get("/api/v1/analysis/task/task-123-a", headers=self.headers_a)
        self.assertEqual(resp_a.status_code, 200)
        self.assertEqual(resp_a.json()["processed"], 5)

        # User B consulta -> 404
        resp_b = self.client.get("/api/v1/analysis/task/task-123-a", headers=self.headers_b)
        self.assertEqual(resp_b.status_code, 404)

    async def test_task_cancelamento_sucesso_e_conflito(self):
        """Cancelar task em running vira cancelled; cancelar task done da 409"""
        async with TestSessionLocal() as db:
            task_running = AsyncTask(
                id="task-run-1",
                task_type="esm",
                session_id="sess-run",
                user_id=str(self.user_a.id),
                status="running",
                progress=2,
                total=10
            )
            task_done = AsyncTask(
                id="task-done-1",
                task_type="esm",
                session_id="sess-done",
                user_id=str(self.user_a.id),
                status="done",
                progress=10,
                total=10
            )
            db.add_all([task_running, task_done])
            await db.commit()

        # Cancela running -> 200
        resp_cancel = self.client.post("/api/v1/analysis/task/task-run-1/cancel", headers=self.headers_a)
        self.assertEqual(resp_cancel.status_code, 200)
        self.assertEqual(resp_cancel.json()["status"], "cancelled")

        # Cancela done -> 409
        resp_conflict = self.client.post("/api/v1/analysis/task/task-done-1/cancel", headers=self.headers_a)
        self.assertEqual(resp_conflict.status_code, 409)

    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    @patch("app.services.esm_service._atualizar")
    @patch("app.services.esm_service.enviar_email_conclusao_task_sync")
    async def test_worker_run_esm_analysis_falha_biologica_continua(
        self, mock_email, mock_atualizar, mock_status_db, mock_get_predictor
    ):
        """Linha com ValueError biológico recebe None e o restante termina com sucesso"""
        mock_status_db.return_value = "running"
        mock_pred = MagicMock()
        # Primeira chamada retorna score 1.25, segunda lanca ValueError (aminoacido invalido)
        mock_pred.predict.side_effect = [1.25, ValueError("Aminoacido mutante invalido: 'Z'")]
        mock_get_predictor.return_value = mock_pred

        df = pd.DataFrame({
            "seq": ["MEEPQ", "MEEPQ"],
            "pos": [1, 2],
            "old_aa": ["M", "E"],
            "new_aa": ["A", "Z"]
        })
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-bio-test",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email="usera@peptidelab.com",
            notify_email=True
        )

        res_df = sess.sheets["sheet1"]
        self.assertIn("Esm1vScore", res_df.columns)
        self.assertEqual(res_df["Esm1vScore"].iloc[0], 1.25)
        self.assertTrue(pd.isna(res_df["Esm1vScore"].iloc[1]))

        # Confirma chamada de conclusao com done
        mock_atualizar.assert_any_call("task-bio-test", status="done", progress=2, finished_at=mock_atualizar.call_args[1]["finished_at"])
        mock_email.assert_called_once()
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    @patch("app.services.esm_service._atualizar")
    async def test_worker_run_esm_analysis_cancelamento_nao_grava_dataframe(
        self, mock_atualizar, mock_status_db, mock_get_predictor
    ):
        """Task cancelada durante ou antes do commit nao sobrescreve o DataFrame"""
        # Status inicial running, depois vira cancelled
        mock_status_db.side_effect = ["running", "cancelled"]
        mock_pred = MagicMock()
        mock_pred.predict.return_value = 0.5
        mock_get_predictor.return_value = mock_pred

        df = pd.DataFrame({
            "seq": ["MEEPQ"],
            "pos": [1],
            "old_aa": ["M"],
            "new_aa": ["A"]
        })
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-cancel-test",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa"
        )

        res_df = sess.sheets["sheet1"]
        self.assertNotIn("Esm1vScore", res_df.columns)
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    @patch("app.services.esm_service._atualizar")
    async def test_worker_run_esm_analysis_autenticado_com_ownership(
        self, mock_atualizar, mock_status_db, mock_get_predictor
    ):
        """Worker acessa com sucesso sessao autenticada quando user_id coincide"""
        mock_status_db.return_value = "running"
        mock_pred = MagicMock()
        mock_pred.predict.return_value = 0.88
        mock_get_predictor.return_value = mock_pred

        df = pd.DataFrame({
            "seq": ["MEEPQ"],
            "pos": [1],
            "old_aa": ["M"],
            "new_aa": ["A"]
        })
        user_id = str(self.user_a.id)
        sess = criar_sessao(sheets={"sheet1": df}, user_id=user_id)

        # 1. Sem user_id -> erro de sessao expirada ou nao encontrada
        run_esm_analysis(
            task_id="task-unauth-test",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_id=None
        )
        mock_atualizar.assert_called_with("task-unauth-test", status="error", error="Sessao expirada ou nao encontrada", finished_at=mock_atualizar.call_args[1]["finished_at"])

        # 2. Com user_id correto -> sucesso
        run_esm_analysis(
            task_id="task-auth-test",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_id=user_id
        )
        res_df = sess.sheets["sheet1"]
        self.assertIn("Esm1vScore", res_df.columns)
        self.assertEqual(res_df["Esm1vScore"].iloc[0], 0.88)
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    @patch("app.services.esm_service._atualizar")
    async def test_worker_run_esm_analysis_cancelamento_imediato(
        self, mock_atualizar, mock_status_db, mock_get_predictor
    ):
        """Task já cancelada antes de rodar predictor não deve atualizar status para running"""
        mock_status_db.return_value = "cancelled"
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-cancelled-early",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa"
        )
        mock_get_predictor.assert_not_called()
        # Não pode ter sido atualizada para running
        for call_args in mock_atualizar.call_args_list:
            self.assertNotEqual(call_args[1].get("status"), "running")
        remover_sessao(sess.session_id)

    @patch("app.api.routes.analysis._TORCH_AVAILABLE", True)
    async def test_escolha_notificacao_persistida_por_tarefa(self):
        """Usuário autenticado agenda com notify_email=True e a escolha é gravada na task"""
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df}, user_id=str(self.user_a.id))

        resp = self.client.post("/api/v1/analysis/run-esm1v", json={
            "session_id": sess.session_id,
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old_aa",
            "col_new_aa": "new_aa",
            "notify_email": True
        }, headers=self.headers_a)

        self.assertEqual(resp.status_code, 202)
        task_id = resp.json()["task_id"]

        async with TestSessionLocal() as db:
            task = await db.get(AsyncTask, task_id)
            self.assertIsNotNone(task)
            payload = json.loads(task.payload)
            self.assertTrue(payload["notify_email"])
            self.assertEqual(payload["user_email"], "usera@peptidelab.com")
            self.assertEqual(task.user_id, str(self.user_a.id))
        remover_sessao(sess.session_id)

    @patch("app.api.routes.analysis._TORCH_AVAILABLE", True)
    async def test_destinatario_determinado_pela_conta_e_ignora_substituicao(self):
        """Tentativa de enviar email arbitrário pelo cliente é ignorada e usa email da conta"""
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df}, user_id=str(self.user_a.id))

        # 1. Usuário logado injetando email alternativo no JSON
        resp = self.client.post("/api/v1/analysis/run-esm1v", json={
            "session_id": sess.session_id,
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old_aa",
            "col_new_aa": "new_aa",
            "notify_email": True,
            "user_email": "attacker@evil.com"
        }, headers=self.headers_a)

        self.assertEqual(resp.status_code, 202)
        task_id = resp.json()["task_id"]

        async with TestSessionLocal() as db:
            task = await db.get(AsyncTask, task_id)
            payload = json.loads(task.payload)
            self.assertEqual(payload["user_email"], "usera@peptidelab.com")
            self.assertNotEqual(payload["user_email"], "attacker@evil.com")

        # 2. Usuário anônimo enviando notify_email: deve ser forçado a False e email None
        sess_anon = criar_sessao(sheets={"sheet1": df})
        resp_anon = self.client.post("/api/v1/analysis/run-esm1v", json={
            "session_id": sess_anon.session_id,
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old_aa",
            "col_new_aa": "new_aa",
            "notify_email": True,
            "user_email": "victim@somewhere.com"
        })
        self.assertEqual(resp_anon.status_code, 202)
        anon_task_id = resp_anon.json()["task_id"]
        async with TestSessionLocal() as db:
            anon_task = await db.get(AsyncTask, anon_task_id)
            anon_payload = json.loads(anon_task.payload)
            self.assertFalse(anon_payload["notify_email"])
            self.assertIsNone(anon_payload["user_email"])

        remover_sessao(sess.session_id)
        remover_sessao(sess_anon.session_id)

    @patch("app.services.esm_service.despachar_notificacao_task")
    @patch("app.services.esm_service._registrar_metricas_finais")
    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    async def test_worker_run_esm_sucesso_com_envio_solicitado(
        self, mock_status_db, mock_get_predictor, mock_metricas, mock_despachar
    ):
        """Worker no sucesso dispara despachar_notificacao_task com tipo 'done' e dados corretos"""
        mock_status_db.return_value = "running"
        mock_pred = MagicMock()
        mock_pred.predict.return_value = 0.42
        mock_get_predictor.return_value = mock_pred

        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-success-notify",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email="usera@peptidelab.com",
            notify_email=True,
            job_id="job-abc"
        )

        mock_metricas.assert_called_with("task-success-notify", status="done", progress=1)
        mock_despachar.assert_called_once_with(
            task_id="task-success-notify",
            tipo="done",
            sheet_name="sheet1",
            destinatario="usera@peptidelab.com",
            total_linhas=1,
            job_id="job-abc"
        )
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.despachar_notificacao_task")
    @patch("app.services.esm_service._registrar_metricas_finais")
    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    async def test_worker_run_esm_sucesso_sem_envio_solicitado(
        self, mock_status_db, mock_get_predictor, mock_metricas, mock_despachar
    ):
        """Worker no sucesso com notify_email=False NÃO dispara notificação"""
        mock_status_db.return_value = "running"
        mock_pred = MagicMock()
        mock_pred.predict.return_value = 0.42
        mock_get_predictor.return_value = mock_pred

        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-success-no-notify",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email=None,
            notify_email=False
        )

        mock_metricas.assert_called_with("task-success-no-notify", status="done", progress=1)
        mock_despachar.assert_not_called()
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.despachar_notificacao_task")
    @patch("app.services.esm_service._registrar_metricas_finais")
    async def test_worker_run_esm_falha_definitiva_com_envio_solicitado(
        self, mock_metricas, mock_despachar
    ):
        """Falha definitiva por sheet inexistente dispara notificação de erro sem stack trace"""
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-fail-notify",
            session_id=sess.session_id,
            sheet_name="sheet_inexistente",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email="usera@peptidelab.com",
            notify_email=True,
            job_id="job-fail-1"
        )

        mock_metricas.assert_called_with(
            "task-fail-notify", status="error", error="Sheet 'sheet_inexistente' nao encontrada"
        )
        mock_despachar.assert_called_once_with(
            task_id="task-fail-notify",
            tipo="error",
            sheet_name="sheet_inexistente",
            destinatario="usera@peptidelab.com",
            job_id="job-fail-1"
        )
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.despachar_notificacao_task")
    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    async def test_worker_run_esm_cancelamento_sem_envio(
        self, mock_status_db, mock_get_predictor, mock_despachar
    ):
        """Tarefa cancelada não envia nenhum e-mail"""
        mock_status_db.return_value = "cancelled"
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-cancelled",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email="usera@peptidelab.com",
            notify_email=True
        )

        mock_despachar.assert_not_called()
        remover_sessao(sess.session_id)

    @patch("app.services.esm_service.despachar_notificacao_task")
    @patch("app.services.esm_service._registrar_metricas_finais")
    @patch("app.services.esm_service.get_predictor")
    @patch("app.services.esm_service._obter_status_db")
    async def test_falha_provedor_resend_sem_alteracao_do_resultado_cientifico(
        self, mock_status_db, mock_get_predictor, mock_metricas, mock_despachar
    ):
        """Se despachar_notificacao falhar, os scores biológicos da sessão continuam intactos e salvos"""
        mock_status_db.return_value = "running"
        mock_pred = MagicMock()
        mock_pred.predict.return_value = 0.99
        mock_get_predictor.return_value = mock_pred
        mock_despachar.return_value = False  # Simula falha do Resend

        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [1], "old_aa": ["M"], "new_aa": ["A"]})
        sess = criar_sessao(sheets={"sheet1": df})

        run_esm_analysis(
            task_id="task-provider-failure",
            session_id=sess.session_id,
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old_aa",
            col_new_aa="new_aa",
            user_email="usera@peptidelab.com",
            notify_email=True
        )

        # O resultado científico deve estar na sessão apesar do erro de envio
        res_df = sess.sheets["sheet1"]
        self.assertIn("Esm1vScore", res_df.columns)
        self.assertEqual(res_df["Esm1vScore"].iloc[0], 0.99)
        mock_metricas.assert_called_with("task-provider-failure", status="done", progress=1)
        remover_sessao(sess.session_id)

if __name__ == "__main__":
    unittest.main()
