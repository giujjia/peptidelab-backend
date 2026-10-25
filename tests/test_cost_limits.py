"""Limites de custo em rotas publicas e de tarefas (I11)"""
import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.services import analysis_session  # noqa: E402

XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _csv(nome, linhas=1):
    conteudo = pd.DataFrame({"k": list(range(linhas)), "v": list(range(linhas))}).to_csv(index=False).encode()
    return ("files", (nome, io.BytesIO(conteudo), "text/csv"))


def _xlsx(nome, linhas=50):
    buf = io.BytesIO()
    pd.DataFrame({"k": list(range(linhas))}).to_excel(buf, index=False)
    return ("files", (nome, io.BytesIO(buf.getvalue()), XLSX_MIME))


class TestCostLimits(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _sessao(self, nomes=("a.csv", "b.csv")):
        resp = self.client.post("/api/v1/analysis/upload", files=[_csv(n) for n in nomes])
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["session_id"], sorted(resp.json()["sheets"])

    def test_run_example_tem_limite_por_ip(self):
        codigos = [self.client.post("/api/v1/processor/run-example/missense").status_code for _ in range(6)]
        self.assertNotIn(429, codigos[:5])
        self.assertEqual(codigos[5], 429)

    def test_upload_tem_limite_por_ip(self):
        codigos = [self.client.post("/api/v1/analysis/upload", files=[_csv("a.csv")]).status_code for _ in range(11)]
        self.assertNotIn(429, codigos[:10])
        self.assertEqual(codigos[10], 429)

    def test_upload_rejeita_arquivos_demais(self):
        resp = self.client.post("/api/v1/analysis/upload", files=[_csv(f"f{i}.csv") for i in range(11)])
        self.assertEqual(resp.status_code, 413)

    def test_upload_rejeita_linhas_acima_do_limite(self):
        with mock.patch.object(settings, "ANALYSIS_MAX_ROWS", 5):
            resp = self.client.post("/api/v1/analysis/upload", files=[_csv("a.csv", linhas=10)])
        self.assertEqual(resp.status_code, 413)

    def test_import_rejeita_linhas_acima_do_limite(self):
        sid, _ = self._sessao(("a.csv",))
        with mock.patch.object(settings, "ANALYSIS_MAX_ROWS", 5):
            resp = self.client.post("/api/v1/analysis/import-files", data={"session_id": sid},
                                    files=[_csv("grande.csv", linhas=10)])
        self.assertEqual(resp.status_code, 413)

    def test_xlsx_descompactado_grande_rejeitado_antes_do_pandas(self):
        with mock.patch.object(settings, "ANALYSIS_MAX_XLSX_UNCOMPRESSED", 1000), \
             mock.patch("pandas.read_excel") as leitor:
            resp = self.client.post("/api/v1/analysis/upload", files=[_xlsx("p.xlsx")])
            leitor.assert_not_called()
        self.assertEqual(resp.status_code, 413)

    def test_xlsx_dentro_do_limite_continua_aceito(self):
        resp = self.client.post("/api/v1/analysis/upload", files=[_xlsx("p.xlsx")])
        self.assertEqual(resp.status_code, 200, resp.text)

    def test_visitante_limitado_a_uma_tarefa_ativa_por_sessao(self):
        sid, (a, b) = self._sessao()
        corpo = {"session_id": sid, "sheet_a": a, "sheet_b": b, "col_key": "k"}
        self.assertEqual(self.client.post("/api/v1/analysis/run-compare", json=corpo).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/analysis/run-compare", json=corpo).status_code, 429)

    def test_limite_global_de_tarefas(self):
        sid, (a, b) = self._sessao()
        corpo = {"session_id": sid, "sheet_a": a, "sheet_b": b, "col_key": "k"}
        with mock.patch.object(settings, "TASKS_MAX_ACTIVE_GLOBAL", 0):
            self.assertEqual(self.client.post("/api/v1/analysis/run-compare", json=corpo).status_code, 503)

    def test_criacao_de_tarefas_tem_limite_por_ip(self):
        with mock.patch.object(settings, "TASKS_MAX_ACTIVE_GUEST_SESSION", 100):
            sid, (a, b) = self._sessao()
            corpo = {"session_id": sid, "sheet_a": a, "sheet_b": b, "col_key": "k"}
            codigos = [self.client.post("/api/v1/analysis/run-compare", json=corpo).status_code for _ in range(11)]
        self.assertNotIn(429, codigos[:10])
        self.assertEqual(codigos[10], 429)


if __name__ == "__main__":
    unittest.main()
