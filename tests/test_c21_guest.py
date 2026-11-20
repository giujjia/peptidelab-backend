"""Revisao integral de 31/10/2026 (C21): falha do servidor no visitante e no exemplo nao expoe
caminhos e arquivo binario e erro do usuario (V14)"""
import os
import sys

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import jobs, processor  # noqa: E402
from app.main import app  # noqa: E402


class TestGuestError:
    def test_server_failure_does_not_expose_path(self, monkeypatch):
        monkeypatch.setattr(jobs, "REF_NP", "/caminho/interno/inexistente.fasta")
        resp = TestClient(app).post("/api/v1/jobs/guest", data={
            "mutation_type": "missense", "input_mode": "text", "input_text": "NP_1.1:p.Glu2Ala"})
        assert resp.status_code == 500
        assert "/caminho/interno" not in resp.text

    def test_failing_example_does_not_expose_path(self, monkeypatch):
        monkeypatch.setattr(processor, "REF_NP", "/caminho/interno/inexistente.fasta")
        resp = TestClient(app).post("/api/v1/processor/run-example/missense")
        assert resp.status_code == 500
        assert "/caminho/interno" not in resp.text

    def test_binary_file_is_user_error(self, tmp_path, monkeypatch):
        reference = tmp_path / "np.fasta"
        reference.write_text(">NP_1.1\nMEEPQSDPSVEPPLSQETF\n")
        monkeypatch.setattr(jobs, "REF_NP", str(reference))
        resp = TestClient(app).post("/api/v1/jobs/guest", data={"mutation_type": "missense", "input_mode": "file"},
                                    files={"file": ("v.txt", b"\xff\xfe\x00\x81", "text/plain")})
        assert resp.status_code == 400
        assert "UTF-8" in resp.json()["detail"]
