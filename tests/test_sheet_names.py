"""Nomes de abas sem colisao no upload (I63) e tabelas SQLite sem reuso (I29)"""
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
from app.services import analysis_session  # noqa: E402
from app.services.session_store import SessionStore  # noqa: E402


class TestUploadSheetNames(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _csv(self, nome, valor):
        conteudo = pd.DataFrame({"x": [valor]}).to_csv(index=False).encode()
        return ("files", (nome, io.BytesIO(conteudo), "text/csv"))

    def test_csvs_com_mesmo_nome_normalizado_preservam_os_dois(self):
        resp = self.client.post("/api/v1/analysis/upload", files=[self._csv("same.csv", 1), self._csv("SAME.csv", 2)])
        self.assertEqual(resp.status_code, 200, resp.text)
        abas = resp.json()["sheets"]
        self.assertEqual(len(abas), 2)
        sid = resp.json()["session_id"]
        valores = set()
        for nome in abas:
            dados = self.client.get(f"/api/v1/analysis/sheet/{sid}/{nome}").json()["data"]
            valores.add(dados[0]["x"])
        self.assertEqual(valores, {1, 2})

    def test_nomes_distintos_continuam_iguais(self):
        resp = self.client.post("/api/v1/analysis/upload", files=[self._csv("a.csv", 1), self._csv("b.csv", 2)])
        self.assertEqual(sorted(resp.json()["sheets"]), ["a_data", "b_data"])


class TestSessionStoreTables(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SessionStore(str(Path(self.tmp.name) / "s.db"))

    def tearDown(self):
        self.tmp.cleanup()

    def test_criar_apos_deletar_nao_sobrescreve_aba_existente(self):
        self.store.escrever_aba("a", pd.DataFrame({"v": ["A"]}))
        self.store.escrever_aba("b", pd.DataFrame({"v": ["B"]}))
        self.store.deletar_aba("a")
        self.store.escrever_aba("c", pd.DataFrame({"v": ["C"]}))
        self.assertEqual(self.store.ler_aba("b")["v"].tolist(), ["B"])
        self.assertEqual(self.store.ler_aba("c")["v"].tolist(), ["C"])

    def test_coluna_removida_nao_aparece_na_pagina(self):
        self.store.escrever_aba("t", pd.DataFrame({"x": [1], "y": [2]}))
        self.store.escrever_aba("t", pd.DataFrame({"x": [1]}))
        pagina = self.store.obter_pagina_aba("t", 1, 50)
        self.assertNotIn("y", pagina["all_columns"])
        self.assertEqual(pagina["data"], [{"x": 1}])
        self.assertEqual(list(self.store.ler_aba("t").columns), ["x"])

    def test_coluna_nova_apos_remocao_recebe_dado_correto(self):
        self.store.escrever_aba("t", pd.DataFrame({"x": [1], "y": [2]}))
        self.store.escrever_aba("t", pd.DataFrame({"x": [1]}))
        self.store.escrever_aba("t", pd.DataFrame({"x": [1], "z": [3]}))
        self.assertEqual(self.store.obter_pagina_aba("t", 1, 50)["data"], [{"x": 1, "z": 3}])

    def test_reescrever_mesma_aba_mantem_tabela(self):
        self.store.escrever_aba("t", pd.DataFrame({"x": [1]}))
        antes = self.store.obter_mapeamento()["original_to_safe"]["t"]["safe_table"]
        self.store.escrever_aba("t", pd.DataFrame({"x": [2]}))
        depois = self.store.obter_mapeamento()["original_to_safe"]["t"]["safe_table"]
        self.assertEqual(antes, depois)
        self.assertEqual(self.store.ler_aba("t")["x"].tolist(), [2])


if __name__ == "__main__":
    unittest.main()
