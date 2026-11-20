"""Posse por tentativa no worker (I26, I59, I60) e versao de aba (I09)"""
import os
import sqlite3
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.services import analysis_session  # noqa: E402
from app.services.session_store import SessionStore, SheetVersionConflict  # noqa: E402
from app.worker import maintenance, run_worker  # noqa: E402
from app.worker.job_runner import run_async_task_by_id, run_job_by_id  # noqa: E402


def _job(status=JobStatus.PROCESSING, attempts=1, heartbeat=None, criado=None):
    with SyncSessionLocal() as db:
        job = Job(id=uuid.uuid4(), user_id=uuid.uuid4(), mutation_type=MutationType.missense,
                  input_mode="text", input_text=None, status=status, attempts=attempts,
                  heartbeat_at=heartbeat, created_at=criado)
        db.add(job)
        db.commit()
        return job.id


def _task(status="running", attempts=1, heartbeat=None, criado=None, task_type="compare"):
    with SyncSessionLocal() as db:
        task = AsyncTask(id=str(uuid.uuid4()), task_type=task_type, session_id="inexistente",
                         status=status, attempts=attempts, heartbeat_at=heartbeat, created_at=criado,
                         payload='{"sheet_a": "a", "sheet_b": "b", "col_key": "k"}')
        db.add(task)
        db.commit()
        return task.id


def _ler(model, entity_id):
    with SyncSessionLocal() as db:
        return db.get(model, entity_id)


class _LimpaFilas(unittest.TestCase):
    def setUp(self):
        with SyncSessionLocal() as db:
            db.query(Job).delete()
            db.query(AsyncTask).delete()
            db.commit()


class TestPosseJob(_LimpaFilas):
    def test_tentativa_obsoleta_nao_grava_resultado(self):
        jid = _job(attempts=2)
        run_job_by_id(str(jid), attempt=1)
        self.assertEqual(_ler(Job, jid).status, JobStatus.PROCESSING)

    def test_tentativa_atual_grava_resultado(self):
        jid = _job(attempts=2)
        run_job_by_id(str(jid), attempt=2)
        # Sem input o Job falha, mas o desfecho e gravado pela dona
        self.assertEqual(_ler(Job, jid).status, JobStatus.FAILED)

    def test_resultado_tardio_nao_substitui_estado_final(self):
        jid = _job(status=JobStatus.COMPLETED, attempts=1)
        run_job_by_id(str(jid), attempt=1)
        self.assertEqual(_ler(Job, jid).status, JobStatus.COMPLETED)


class TestPosseAsyncTask(_LimpaFilas):
    def test_erro_de_tentativa_obsoleta_descartado(self):
        tid = _task(attempts=2)
        # Sessao inexistente faz o servico tentar gravar error
        run_async_task_by_id(tid, attempt=1)
        self.assertEqual(_ler(AsyncTask, tid).status, "running")

    def test_tentativa_atual_grava(self):
        tid = _task(attempts=2)
        run_async_task_by_id(tid, attempt=2)
        self.assertEqual(_ler(AsyncTask, tid).status, "error")

    def test_cancelada_nao_volta_a_ser_alterada(self):
        tid = _task(status="cancelled", attempts=1)
        run_async_task_by_id(tid, attempt=1)
        self.assertEqual(_ler(AsyncTask, tid).status, "cancelled")


class TestHeartbeat(_LimpaFilas):
    def test_heartbeat_so_renova_para_a_dona(self):
        antigo = datetime.now(timezone.utc) - timedelta(minutes=10)
        jid = _job(attempts=2, heartbeat=antigo)
        self.assertFalse(run_worker.HeartbeatUpdater(Job, jid, 1, JobStatus.PROCESSING).beat())
        hb = _ler(Job, jid).heartbeat_at.replace(tzinfo=timezone.utc)
        self.assertLess(hb, datetime.now(timezone.utc) - timedelta(minutes=5))
        self.assertTrue(run_worker.HeartbeatUpdater(Job, jid, 2, JobStatus.PROCESSING).beat())

    def test_heartbeat_para_quando_registro_volta_a_fila(self):
        tid = _task(status="pending", attempts=1)
        self.assertFalse(run_worker.HeartbeatUpdater(AsyncTask, tid, 1, "running").beat())


class TestReaper(_LimpaFilas):
    def test_heartbeat_nulo_e_recuperado(self):
        jid = _job(heartbeat=None, attempts=1)
        tid = _task(heartbeat=None, attempts=1)
        maintenance.reap_stuck_tasks()
        self.assertEqual(_ler(Job, jid).status, JobStatus.PENDING)
        self.assertEqual(_ler(AsyncTask, tid).status, "pending")

    def _reaper_com_concorrencia(self, jid, mudanca):
        real = maintenance.update
        feito = []

        def update_apos_mudanca(model):
            # Mudanca concorrente ocorre entre a leitura do reaper e o update
            if model is Job and not feito:
                feito.append(True)
                with SyncSessionLocal() as outra:
                    mudanca(outra.get(Job, jid))
                    outra.commit()
            return real(model)

        with mock.patch.object(maintenance, "update", side_effect=update_apos_mudanca):
            maintenance.reap_stuck_tasks()
        self.assertTrue(feito)

    def test_heartbeat_renovado_apos_leitura_nao_e_liberado(self):
        jid = _job(heartbeat=datetime.now(timezone.utc) - timedelta(minutes=10), attempts=1)
        self._reaper_com_concorrencia(jid, lambda j: setattr(j, "heartbeat_at", datetime.now(timezone.utc)))
        self.assertEqual(_ler(Job, jid).status, JobStatus.PROCESSING)

    def test_nova_tentativa_apos_leitura_nao_e_liberada(self):
        jid = _job(heartbeat=datetime.now(timezone.utc) - timedelta(minutes=10), attempts=1)
        self._reaper_com_concorrencia(jid, lambda j: setattr(j, "attempts", 2))
        job = _ler(Job, jid)
        self.assertEqual((job.status, job.attempts), (JobStatus.PROCESSING, 2))


class TestReivindicacao(_LimpaFilas):
    def test_falha_de_submit_devolve_para_a_fila(self):
        jid = _job(status=JobStatus.PENDING, attempts=0)
        with SyncSessionLocal() as db:
            entity_id, tentativa, _ = run_worker.claim_next(db, "job")
        self.assertEqual((entity_id, tentativa), (jid, 1))
        run_worker.release_claim("job", entity_id, tentativa)
        job = _ler(Job, jid)
        self.assertEqual((job.status, job.attempts, job.heartbeat_at), (JobStatus.PENDING, 0, None))

    def test_loop_com_submit_falho_para_heartbeat_e_devolve(self):
        jid = _job(status=JobStatus.PENDING, attempts=0)
        criados = []

        class Updater(run_worker.HeartbeatUpdater):
            def __init__(self, *a, **kw):
                super().__init__(*a, **kw)
                criados.append(self)

        class Executor:
            def __init__(self, *a, **kw):
                pass

            def submit(self, *a, **kw):
                run_worker.shutdown_requested.set()
                raise RuntimeError("pool encerrado")

            def shutdown(self, wait=True):
                pass

        with mock.patch.object(run_worker, "HeartbeatUpdater", Updater), \
                mock.patch.object(run_worker, "ThreadPoolExecutor", Executor), \
                mock.patch.object(run_worker, "run_maintenance_loop"), \
                mock.patch.object(run_worker.signal, "signal"), \
                mock.patch.object(run_worker.time, "sleep"):
            run_worker.shutdown_requested.clear()
            try:
                run_worker.run_worker()
            finally:
                run_worker.shutdown_requested.clear()
        self.assertEqual(len(criados), 1)
        self.assertTrue(criados[0].stop_event.is_set())
        job = _ler(Job, jid)
        self.assertEqual((job.status, job.attempts), (JobStatus.PENDING, 0))

    def test_reivindicacao_condicional_tem_um_unico_dono(self):
        jid = _job(status=JobStatus.PENDING, attempts=0)
        with SyncSessionLocal() as db1, SyncSessionLocal() as db2:
            self.assertIsNotNone(run_worker.claim_next(db1, "job"))
            self.assertIsNone(run_worker.claim_next(db2, "job"))
        self.assertEqual(_ler(Job, jid).attempts, 1)

    def test_tarefa_analitica_nao_espera_fila_de_jobs(self):
        velho = datetime.now(timezone.utc) - timedelta(hours=1)
        for _ in range(3):
            _job(status=JobStatus.PENDING, attempts=0, criado=velho)
        tid = _task(status="pending", attempts=0)
        preferida, obtidos = "job", []
        with SyncSessionLocal() as db:
            for _ in range(2):
                for classe in run_worker.claim_order(preferida):
                    r = run_worker.claim_next(db, classe)
                    if r:
                        break
                obtidos.append(classe)
                preferida = "task" if classe == "job" else "job"
        self.assertEqual(obtidos, ["job", "task"])
        self.assertEqual(_ler(AsyncTask, tid).status, "running")


class TestVersaoAba(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.d / "sessions"))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_escrita_concorrente_detectada(self):
        store = SessionStore(str(self.d / "s.db"))
        store.escrever_aba("t", pd.DataFrame({"x": [1]}))
        df, versao = store.ler_aba_versionada("t")
        store.escrever_aba("t", pd.DataFrame({"x": [1], "Gene": ["GA"]}))
        with self.assertRaises(SheetVersionConflict):
            store.escrever_aba("t", df.assign(UniProt_ID="P1"), versao_esperada=versao)
        # Alteracao concorrente preservada e nenhuma tabela temporaria sobra
        self.assertEqual(list(store.ler_aba("t").columns), ["x", "Gene"])
        with sqlite3.connect(store.db_path) as conn:
            tabelas = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")]
        self.assertFalse([t for t in tabelas if t.startswith("_tmp_")])

    def test_sessoes_independentes_nao_perdem_alteracao(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1, 2]})})
        a = analysis_session.obter_sessao(sessao.session_id)
        b = analysis_session.obter_sessao(sessao.session_id)
        df_a, df_b = a.sheets["t"], b.sheets["t"]
        a.sheets["t"] = df_a.assign(Gene="G")
        with self.assertRaises(SheetVersionConflict):
            b.sheets["t"] = df_b[df_b["x"] > 1]
        self.assertIn("Gene", analysis_session.obter_sessao(sessao.session_id).sheets["t"].columns)

    def test_mesma_sessao_grava_em_sequencia(self):
        sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"x": [1]})})
        s = analysis_session.obter_sessao(sessao.session_id)
        df = s.sheets["t"]
        s.sheets["t"] = df.assign(a=1)
        s.sheets["t"] = df.assign(a=1, b=2)
        self.assertEqual(list(s.sheets["t"].columns), ["x", "a", "b"])

    def test_tipos_preservados_na_troca(self):
        store = SessionStore(str(self.d / "s.db"))
        store.escrever_aba("t", pd.DataFrame({"n": [1, 2], "f": [0.5, 1.5], "s": ["a", None]}))
        df = store.ler_aba("t")
        self.assertEqual(df["n"].tolist(), [1, 2])
        self.assertEqual(df["f"].tolist(), [0.5, 1.5])
        self.assertTrue(pd.isna(df["s"].iloc[1]))

    def test_add_genes_responde_409_quando_aba_muda_durante_consulta(self):
        client = TestClient(app)
        sessao = analysis_session.criar_sessao({"data": pd.DataFrame({"acc": ["NP_1"]})})

        def consulta_lenta(valores):
            # Outra requisicao altera a aba enquanto os genes sao consultados
            outra = analysis_session.obter_sessao(sessao.session_id)
            outra.sheets["data"] = outra.sheets["data"].assign(Nota="editada")
            return {v: "GA" for v in valores}

        with mock.patch("app.api.routes.analysis.lookup_gene_symbols_batch", side_effect=consulta_lenta):
            resp = client.post("/api/v1/analysis/add-genes",
                               json={"session_id": sessao.session_id, "sheet_name": "data", "target_column": "acc"})
        self.assertEqual(resp.status_code, 409, resp.text)
        self.assertIn("Nota", analysis_session.obter_sessao(sessao.session_id).sheets["data"].columns)


if __name__ == "__main__":
    unittest.main()
