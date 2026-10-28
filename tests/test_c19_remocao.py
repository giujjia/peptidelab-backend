"""Remocao confirmada sobre a versao da aba mostrada na previa (N03)"""
import os
import sys

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402


class TestRemocaoComVersaoDaPrevia:
    def _sessao(self):
        from app.services import analysis_session
        df = pd.DataFrame({"k": ["contaminant_1", "a", "contaminant_2", "b"]})
        return analysis_session.criar_sessao({"aba": df})

    def _remover(self, cliente, sid, **extra):
        return cliente.post("/api/v1/analysis/remove-contaminants", json={
            "session_id": sid, "sheet_name": "aba", "target_column": "k", "keyword": "contaminant", **extra})

    def test_remocao_sobre_aba_alterada_depois_da_previa_recebe_409(self):
        from app.services import analysis_session
        sid = self._sessao().session_id
        cliente = TestClient(app)
        previa = self._remover(cliente, sid, dry_run=True).json()
        assert previa["removed_count"] == 2
        # Outra aba do navegador grava a planilha antes da confirmacao
        outra = analysis_session.obter_sessao(sid)
        outra.sheets["aba"] = pd.DataFrame({"k": ["contaminant_1", "a", "contaminant_2", "b", "contaminant_3"]})
        resp = self._remover(cliente, sid, expected_version=previa["sheet_version"])
        assert resp.status_code == 409
        assert len(analysis_session.obter_sessao(sid).sheets["aba"]) == 5

    def test_remocao_sem_mudanca_aplica(self):
        from app.services import analysis_session
        sid = self._sessao().session_id
        cliente = TestClient(app)
        previa = self._remover(cliente, sid, dry_run=True).json()
        resp = self._remover(cliente, sid, expected_version=previa["sheet_version"])
        assert resp.status_code == 200, resp.text
        assert resp.json()["removed_count"] == 2
        assert len(analysis_session.obter_sessao(sid).sheets["aba"]) == 2
