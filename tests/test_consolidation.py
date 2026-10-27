"""Pontos consolidados no C16 (I33): atualizacao de task e despacho dos processadores"""
import json
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.processors import dispatch  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.services import compare_service  # noqa: E402


class TestAtualizacaoDeTask(unittest.TestCase):
    def test_nova_aba_do_compare_preserva_metricas_e_notificacao(self):
        tid = str(uuid.uuid4())
        meta = {"metrics": {"total_time_seconds": 3}, "notification": {"status": "sent"}}
        with SyncSessionLocal() as db:
            db.add(AsyncTask(id=tid, task_type="compare", session_id="s", status="running",
                             result_metadata=json.dumps(meta)))
            db.commit()
        compare_service._atualizar(tid, status="done", nova_aba="cmp_ab")
        with SyncSessionLocal() as db:
            task = db.get(AsyncTask, tid)
            gravado = json.loads(task.result_metadata)
        self.assertEqual(task.status, "done")
        self.assertEqual(gravado, {**meta, "nova_aba": "cmp_ab"})


class TestDespacho(unittest.TestCase):
    def test_saidas_por_tipo_e_resumo_iguais_em_todos_os_fluxos(self):
        chamadas = {}

        def falso(nome):
            def f(*args):
                chamadas[nome] = args
                return {"aceitas": 1, "rejeitadas": []}
            return f

        processadores = {t: falso(t.value) for t in MutationType}
        with tempfile.TemporaryDirectory() as d:
            base = os.path.join(d, "x")
            saidas, _ = dispatch.executar("frameshift", "in.txt", base, processadores, "np", "nm", "cds")
            self.assertEqual(saidas, {"fasta": f"{base}_frameshift.fasta", "inframe": f"{base}_inframe.fasta",
                                      "ext": f"{base}_ext.fasta"})
            self.assertEqual(chamadas["frameshift"], ("in.txt", "nm", "cds", *saidas.values()))
            self.assertTrue(Path(f"{base}_summary.json").exists())
            saidas, _ = dispatch.executar(MutationType.missense, "in.txt", base, processadores, "np", "nm", "cds")
            self.assertEqual(chamadas["missense"], ("in.txt", "np", saidas["fasta"], saidas["relation"], saidas["dbf"]))
        with self.assertRaises(ValueError):
            dispatch.executar("silent", "in.txt", "b", processadores, "np", "nm", "cds")


if __name__ == "__main__":
    unittest.main()
