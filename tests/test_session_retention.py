"""Sessao durante tarefa longa, retencao apos o fim e reabertura (I08)"""
import os
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.services import analysis_session  # noqa: E402
from app.worker.job_runner import run_async_task_by_id  # noqa: E402


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()
        with SyncSessionLocal() as db:
            db.query(AsyncTask).delete()
            db.commit()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _sessao_ociosa(self, user_id=None):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1, 2, 3]})}, user_id)
        sessao.last_accessed_at = time.time() - analysis_session.SESSION_TTL - 60
        return sessao

    def _tarefa(self, session_id, status="running", task_type="compare", payload=None):
        with SyncSessionLocal() as db:
            task = AsyncTask(id=str(uuid.uuid4()), task_type=task_type, session_id=session_id,
                             status=status, attempts=1, payload=payload)
            db.add(task)
            db.commit()
            return task.id

    def _existe(self, sessao):
        return os.path.exists(sessao.db_path)


class TestRetencao(_Base):
    def test_tarefa_ativa_protege_sessao_ociosa_na_leitura(self):
        sessao = self._sessao_ociosa()
        self._tarefa(sessao.session_id, status="pending")
        self.assertIsNotNone(analysis_session.obter_sessao(sessao.session_id))

    def test_tarefa_ativa_protege_sessao_no_gc(self):
        sessao = self._sessao_ociosa()
        self._tarefa(sessao.session_id, status="running")
        analysis_session.limpar_sessoes_expiradas()
        self.assertTrue(self._existe(sessao))

    def test_sem_tarefa_sessao_ociosa_expira(self):
        sessao = self._sessao_ociosa()
        self._tarefa(sessao.session_id, status="done")
        analysis_session.limpar_sessoes_expiradas()
        self.assertFalse(self._existe(sessao))

    def test_retencao_apos_fim_da_tarefa(self):
        sessao = self._sessao_ociosa()
        analysis_session.reter_sessao(sessao.session_id)
        analysis_session.limpar_sessoes_expiradas()
        self.assertIsNotNone(analysis_session.obter_sessao(sessao.session_id))
        # Retencao vencida volta a valer so a inatividade
        sessao.retain_until = time.time() - 1
        sessao.last_accessed_at = time.time() - analysis_session.SESSION_TTL - 60
        analysis_session.limpar_sessoes_expiradas()
        self.assertFalse(self._existe(sessao))

    def test_banco_indisponivel_nao_remove_nada(self):
        sessao = self._sessao_ociosa()
        with mock.patch.object(analysis_session, "sessoes_com_tarefa_ativa", side_effect=RuntimeError("db fora")):
            analysis_session.limpar_sessoes_expiradas()
            self.assertIsNotNone(analysis_session.obter_sessao(sessao.session_id))
        self.assertTrue(self._existe(sessao))

    def test_escrita_tardia_nao_recria_sessao_removida(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        aberta = analysis_session.obter_sessao(sessao.session_id)
        df = aberta.sheets["t"]
        analysis_session.remover_sessao(sessao.session_id)
        with self.assertRaises(Exception):
            aberta.sheets["t"] = df.assign(y=1)
        self.assertFalse(self._existe(sessao))

    def test_worker_estende_retencao_ao_terminar(self):
        sessao = analysis_session.criar_sessao({"a": pd.DataFrame({"k": [1]}), "b": pd.DataFrame({"k": [1]})})
        tid = self._tarefa(sessao.session_id, payload='{"sheet_a": "a", "sheet_b": "b", "col_key": "k"}')
        run_async_task_by_id(tid, attempt=1)
        retida = analysis_session.obter_sessao(sessao.session_id).retain_until
        self.assertGreater(retida, time.time() + analysis_session.TASK_RETENTION - 120)


class TestReabertura(_Base):
    def setUp(self):
        super().setUp()
        self.client = TestClient(app)

    def test_reabre_sessao_de_visitante(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1, 2, 3], "y": ["a", "b", "c"]})})
        resp = self.client.get(f"/api/v1/analysis/session/{sessao.session_id}")
        self.assertEqual(resp.status_code, 200, resp.text)
        corpo = resp.json()
        self.assertEqual(corpo["session_id"], sessao.session_id)
        self.assertEqual(corpo["sheets"], {"t": {"columns": ["x", "y"], "row_count": 3}})

    def test_reabre_somente_para_o_dono(self):
        from datetime import datetime, timedelta, timezone
        from app.auth.security import create_access_token, hash_token
        from app.models.session import Session
        from app.models.user import User
        with SyncSessionLocal() as db:
            user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", is_verified=True)
            db.add(user)
            db.commit()
            uid = user.id
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})}, str(uid))
        self.assertEqual(self.client.get(f"/api/v1/analysis/session/{sessao.session_id}").status_code, 404)
        sid = uuid.uuid4()
        token = create_access_token({"sub": str(uid), "sid": str(sid)})
        with SyncSessionLocal() as db:
            db.add(Session(id=sid, token_hash=hash_token(token), user_id=uid,
                           expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
            db.commit()
        resp = self.client.get(f"/api/v1/analysis/session/{sessao.session_id}",
                               headers={"Authorization": f"Bearer {token}"})
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_sessao_inexistente_404(self):
        self.assertEqual(self.client.get(f"/api/v1/analysis/session/{uuid.uuid4()}").status_code, 404)


if __name__ == "__main__":
    unittest.main()
