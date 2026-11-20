"""Deploy sem ESM (C19): a API nao carrega o torch e informa a interface quando o ESM nao existe"""
import os
import subprocess
import sys
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import analysis  # noqa: E402
from app.main import app  # noqa: E402

RAIZ = os.path.join(os.path.dirname(__file__), "..")


def test_api_e_worker_nao_importam_o_torch_ao_iniciar():
    codigo = "import sys, app.main, app.worker.job_runner; print('torch' in sys.modules)"
    saida = subprocess.run([sys.executable, "-c", codigo], cwd=RAIZ, capture_output=True, text=True,
                           env={**os.environ, "PYTHONPATH": RAIZ})
    assert saida.returncode == 0, saida.stderr
    assert saida.stdout.strip().splitlines()[-1] == "False"


def test_servidor_sem_esm_informa_a_interface_e_recusa_o_envio():
    cliente = TestClient(app)
    with mock.patch.object(analysis, "_TORCH_AVAILABLE", False):
        caps = cliente.get("/api/v1/analysis/capabilities").json()
        assert caps["esm"] is False
        assert caps["esm_max_rows"] == 200
        resp = cliente.post("/api/v1/analysis/run-esm1v", json={
            "session_id": "s", "sheet_name": "a", "col_sequence": "x", "col_position": "p",
            "col_old_aa": "o", "col_new_aa": "n"})
    assert resp.status_code == 503
    assert resp.json()["detail"] == analysis.ESM_INDISPONIVEL


def test_servidor_com_esm_informa_a_interface():
    with mock.patch.object(analysis, "_TORCH_AVAILABLE", True):
        caps = TestClient(app).get("/api/v1/analysis/capabilities").json()
        assert caps["esm"] is True
        assert caps["esm_max_rows"] == 200
