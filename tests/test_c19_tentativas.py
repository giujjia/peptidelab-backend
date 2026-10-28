"""Erro de payload por tentativa (Q02) e e-mail de task cancelada (Q12)"""
import os
import sys
import uuid
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.services import esm_service  # noqa: E402
from app.worker import job_runner  # noqa: E402


def _task(status, attempts, payload):
    tid = str(uuid.uuid4())
    with SyncSessionLocal() as db:
        db.add(AsyncTask(id=tid, task_type="esm", session_id="sess-c19", status=status,
                         attempts=attempts, max_attempts=3, payload=payload))
        db.commit()
    return tid


def _status(tid):
    with SyncSessionLocal() as db:
        return db.get(AsyncTask, tid).status


class TestPayloadInvalidoPorTentativa:
    def test_tentativa_antiga_nao_encerra_a_atual(self):
        tid = _task("running", 2, "{payload quebrado")
        job_runner.run_async_task_by_id(tid, attempt=1)
        assert _status(tid) == "running"

    def test_dona_registra_o_erro(self):
        tid = _task("running", 2, "{payload quebrado")
        job_runner.run_async_task_by_id(tid, attempt=2)
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, tid)
            assert task.status == "error"
            assert task.error.startswith("Erro no payload")


class TestEmailDeTaskCancelada:
    def _rodar(self, tid):
        sessao = mock.Mock()
        sessao.sheets = {"aba": pd.DataFrame({"seq": ["MEEPQ"], "pos": [2], "old": ["E"], "new": ["A"]})}
        with mock.patch.object(esm_service, "obter_sessao", return_value=sessao), \
                mock.patch.object(esm_service, "get_predictor") as pred, \
                mock.patch.object(esm_service, "_obter_status_db", return_value="running"), \
                mock.patch.object(esm_service, "despachar_notificacao_task") as notif:
            pred.return_value.predict.return_value = 0.5
            esm_service.run_esm_analysis(tid, "sess-c19", "aba", "seq", "pos", "old", "new",
                                         user_email="sintetico@example.org", notify_email=True)
        return notif

    def test_cancelamento_depois_da_ultima_checagem_nao_envia_conclusao(self):
        # A linha ja esta cancelada quando o done tenta gravar
        tid = _task("cancelled", 1, "{}")
        notif = self._rodar(tid)
        notif.assert_not_called()
        assert _status(tid) == "cancelled"

    def test_conclusao_gravada_envia_conclusao(self):
        tid = _task("running", 1, "{}")
        notif = self._rodar(tid)
        assert _status(tid) == "done"
        assert notif.call_args.kwargs["tipo"] == "done"
