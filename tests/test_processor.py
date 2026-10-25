import unittest
from unittest.mock import patch
import os
import sys
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app

class TestProcessorExamplesAPI(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(app)

    def test_listar_exemplos_disponiveis(self):
        resp = self.client.get("/api/v1/processor/examples")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertIn("examples", data)
        self.assertIn("missense", data["examples"])
        self.assertIn("indel", data["examples"])
        self.assertIn("frameshift", data["examples"])
        self.assertIn("stoploss", data["examples"])
        self.assertIn("analysis", data["examples"])

    def test_obter_conteudo_exemplo_missense(self):
        resp = self.client.get("/api/v1/processor/examples/missense")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["mutation_type"], "missense")
        self.assertIn("NP_000537.3", data["content"])

    def test_download_exemplo_missense(self):
        resp = self.client.get("/api/v1/processor/examples/missense?download=true")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/tab-separated-values", resp.headers.get("content-type", ""))

    def test_obter_exemplo_tipo_invalido_retorna_404(self):
        resp = self.client.get("/api/v1/processor/examples/tipo_inexistente")
        self.assertEqual(resp.status_code, 404)

    @patch("app.api.routes.processor.process_missense")
    def test_execucao_efemera_exemplo_missense(self, mock_process):
        # Simula criação do arquivo de saída pelo processador
        def side_effect(input_f, ref_f, out_fasta, out_tsv, out_dbf):
            with open(out_fasta, "w") as f:
                f.write(">test\nPEPTIDE\n")
        mock_process.side_effect = side_effect

        resp = self.client.post("/api/v1/processor/run-example/missense")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-type"), "application/zip")
        self.assertIn("peptidelab_example_missense.zip", resp.headers.get("content-disposition", ""))

if __name__ == "__main__":
    unittest.main()
