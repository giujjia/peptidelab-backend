import os
import sys
import unittest
import io
from unittest.mock import patch
from fastapi.testclient import TestClient
from app.main import app
from app.core.rate_limiter import limites_memoria

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

def mock_missense(input_file, ref_np, out_fasta, out_tsv, out_dbf):
    with open(out_fasta, "w") as f:
        f.write(">NP_001005277.1\nPEPTIDE")
    with open(out_tsv, "w") as f:
        f.write("NP_001005277.1\tA12G\tPEPTIDE")
    with open(out_dbf, "w") as f:
        f.write(">dbf\nPEPTIDE")

class TestSprintF2(unittest.TestCase):

    def setUp(self):
        self.client = TestClient(app)
        limites_memoria.clear()
        # Define TEST_STORAGE_PATH temporário
        self.old_storage_path = os.environ.get("TEST_STORAGE_PATH")
        os.environ["TEST_STORAGE_PATH"] = "/tmp/peptidelab_test_storage"
        os.makedirs("/tmp/peptidelab_test_storage", exist_ok=True)

        self.patcher = patch("app.api.routes.jobs.process_missense", side_effect=mock_missense)
        self.mock_proc = self.patcher.start()

    def tearDown(self):
        self.patcher.stop()
        if self.old_storage_path is not None:
            os.environ["TEST_STORAGE_PATH"] = self.old_storage_path
        else:
            os.environ.pop("TEST_STORAGE_PATH", None)
        import shutil
        if os.path.exists("/tmp/peptidelab_test_storage"):
            shutil.rmtree("/tmp/peptidelab_test_storage")

    def test_guest_analysis_text_ok(self):
        # 1. Envia requisição válida (1 mutação)
        resp = self.client.post(
            "/api/v1/jobs/guest",
            data={
                "mutation_type": "missense",
                "input_mode": "text",
                "input_text": "NP_001005277.1:p.A12G"
            }
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.headers.get("content-type"), "application/zip")
        self.assertGreater(len(resp.content), 0)

    def test_guest_analysis_text_too_many_mutations(self):
        # 1. Envia requisição com 11 mutações (excede limite de 10)
        lines = "\n".join(["NP_001005277.1:p.A12G"] * 11)
        resp = self.client.post(
            "/api/v1/jobs/guest",
            data={
                "mutation_type": "missense",
                "input_mode": "text",
                "input_text": lines
            }
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Limit of 10 mutations exceeded for Guest Mode", resp.json()["detail"])

    def test_guest_analysis_file_too_large(self):
        # 1. Cria arquivo mock de 101 KB (excede 100 KB)
        large_content = b"A" * (100 * 1024 + 10)
        file_obj = io.BytesIO(large_content)

        resp = self.client.post(
            "/api/v1/jobs/guest",
            data={
                "mutation_type": "missense",
                "input_mode": "file"
            },
            files={"file": ("large_input.txt", file_obj, "text/plain")}
        )
        self.assertEqual(resp.status_code, 400)
        self.assertIn("File size exceeds the 100 KB limit for Guest Mode", resp.json()["detail"])

    def test_guest_analysis_rate_limit(self):
        # 1. Envia 3 requisições que devem passar
        for _ in range(3):
            resp = self.client.post(
                "/api/v1/jobs/guest",
                data={
                    "mutation_type": "missense",
                    "input_mode": "text",
                    "input_text": "NP_001005277.1:p.A12G"
                }
            )
            self.assertEqual(resp.status_code, 200)

        # 2. A 4ª requisição deve falhar com 429
        resp = self.client.post(
            "/api/v1/jobs/guest",
            data={
                "mutation_type": "missense",
                "input_mode": "text",
                "input_text": "NP_001005277.1:p.A12G"
            }
        )
        self.assertEqual(resp.status_code, 429)
        self.assertIn("Request limit exceeded", resp.json()["detail"])
