"""Cenarios concorrentes da vistoria: cancelamento entre leitura e gravacao (I16), tentativa antiga
gravando sobre a nova (I26), metadata concorrente, gravacao de aba sem janela e exclusao explicita (I08)"""
import json
import os
import sys
import tempfile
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
from app.services import analysis_session, compare_service, esm_service, task_status  # noqa: E402
from app.services.task_attempt import TentativaObsoleta, definir_tentativa, limpar_tentativa  # noqa: E402

META_INICIAL = {"notification": {"status": "pending"}}


def _task(status="running", attempts=1, meta=None):
    tid = str(uuid.uuid4())
    with SyncSessionLocal() as db:
        db.add(AsyncTask(id=tid, task_type="compare", session_id="s", status=status, attempts=attempts, progress=1,
                         result_metadata=json.dumps(meta) if meta is not None else None))
        db.commit()
    return tid


def _ler(tid):
    with SyncSessionLocal() as db:
        t = db.get(AsyncTask, tid)
        return t.status, t.attempts, t.progress, json.loads(t.result_metadata) if t.result_metadata else None


def _alterar(tid, **valores):
    with SyncSessionLocal() as db:
        t = db.get(AsyncTask, tid)
        for k, v in valores.items():
            setattr(t, k, v)
        db.commit()


def _entre_leitura_e_gravacao(acao):
    """Executa a acao concorrente depois que a gravacao ja leu a linha e conferiu a posse"""
    original = task_status.e_dona

    def checagem(task):
        resultado = original(task)
        acao(task.id)
        return resultado

    return mock.patch.object(task_status, "e_dona", side_effect=checagem)


class TestCancelamentoNaoRevertido(unittest.TestCase):
    def tearDown(self):
        limpar_tentativa()

    def test_cancelada_entre_leitura_e_gravacao_continua_cancelada(self):
        tid = _task(meta=META_INICIAL)
        with _entre_leitura_e_gravacao(lambda t: _alterar(t, status="cancelled")):
            compare_service._atualizar(tid, status="done", progress=10, nova_aba="cmp_ab")
        status, _, progresso, meta = _ler(tid)
        self.assertEqual((status, progresso), ("cancelled", 1))
        self.assertEqual(meta, META_INICIAL)

    def test_cancelada_durante_a_tentativa_do_worker(self):
        tid = _task(attempts=1)
        definir_tentativa(tid, 1)
        with _entre_leitura_e_gravacao(lambda t: _alterar(t, status="cancelled")):
            compare_service._atualizar(tid, status="done", progress=10)
        self.assertEqual(_ler(tid)[0], "cancelled")

    def test_rota_de_cancelamento_nao_cancela_task_concluida(self):
        tid = _task(status="done")
        resp = TestClient(app).post(f"/api/v1/analysis/task/{tid}/cancel")
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(_ler(tid)[0], "done")


class TestTentativaAntiga(unittest.TestCase):
    def tearDown(self):
        limpar_tentativa()

    def test_tentativa_2_assume_antes_da_gravacao_da_tentativa_1(self):
        tid = _task(attempts=1, meta=META_INICIAL)
        definir_tentativa(tid, 1)
        with _entre_leitura_e_gravacao(lambda t: _alterar(t, attempts=2)):
            compare_service._atualizar(tid, status="done", progress=10, nova_aba="da_tentativa_1")
        status, tentativas, progresso, meta = _ler(tid)
        self.assertEqual((status, tentativas, progresso), ("running", 2, 1))
        self.assertEqual(meta, META_INICIAL)

    def test_metricas_da_tentativa_antiga_nao_entram_no_metadata(self):
        tid = _task(attempts=1, meta=META_INICIAL)
        definir_tentativa(tid, 1)
        with _entre_leitura_e_gravacao(lambda t: _alterar(t, attempts=2)), \
                mock.patch.object(esm_service, "_atualizar"):
            esm_service._registrar_metricas_finais(tid, status="done", progress=10)
        self.assertEqual(_ler(tid)[3], META_INICIAL)

    def test_metadata_alterado_por_outro_processo_e_preservado(self):
        tid = _task(meta=META_INICIAL)
        enviado = {"notification": {"status": "sent"}}
        feito = []

        def notificacao_concorrente(t):
            if not feito:
                feito.append(True)
                _alterar(t, result_metadata=json.dumps(enviado))

        with _entre_leitura_e_gravacao(notificacao_concorrente):
            compare_service._atualizar(tid, status="done", nova_aba="cmp_ab")
        status, _, _, meta = _ler(tid)
        self.assertEqual(status, "done")
        self.assertEqual(meta, {**enviado, "nova_aba": "cmp_ab"})


class TestGravacaoDeAba(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()

    def tearDown(self):
        limpar_tentativa()
        self.patch.stop()
        self.tmp.cleanup()

    def test_posse_perdida_impede_gravacao_da_aba(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        tid = _task(attempts=1)
        definir_tentativa(tid, 1)
        aberta = analysis_session.obter_sessao(sessao.session_id)
        df = aberta.sheets["t"]
        _alterar(tid, status="cancelled")
        with self.assertRaises(TentativaObsoleta):
            aberta.sheets["t"] = df.assign(y=1)
        limpar_tentativa()
        self.assertEqual(list(analysis_session.obter_sessao(sessao.session_id).sheets["t"].columns), ["x"])

    def test_dona_grava_normalmente(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        tid = _task(attempts=1)
        definir_tentativa(tid, 1)
        aberta = analysis_session.obter_sessao(sessao.session_id)
        aberta.sheets["t"] = aberta.sheets["t"].assign(y=1)
        limpar_tentativa()
        self.assertEqual(list(analysis_session.obter_sessao(sessao.session_id).sheets["t"].columns), ["x", "y"])


class TestExclusaoExplicitaDeSessao(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_sessao_com_tarefa_ativa_nao_e_excluida(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        with SyncSessionLocal() as db:
            db.add(AsyncTask(id=str(uuid.uuid4()), task_type="esm", session_id=sessao.session_id, status="running"))
            db.commit()
        self.assertEqual(self.client.delete(f"/api/v1/analysis/session/{sessao.session_id}").status_code, 409)
        self.assertIsNotNone(analysis_session.obter_sessao(sessao.session_id))

    def test_sessao_sem_tarefa_ativa_e_excluida(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        self.assertEqual(self.client.delete(f"/api/v1/analysis/session/{sessao.session_id}").status_code, 200)
        self.assertIsNone(analysis_session.obter_sessao(sessao.session_id))


if __name__ == "__main__":
    unittest.main()
