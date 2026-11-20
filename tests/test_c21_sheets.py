"""Revisao integral de 31/10/2026 (C21): abas sem carga inteira (V04), busca literal (V05),
rotas fora do event loop (V06) e colunas ocultas na exportacao (V07)"""
import asyncio
import io
import os
import sys
import time
from unittest import mock

import httpx
import openpyxl
import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import analysis  # noqa: E402
from app.main import app  # noqa: E402
from app.services import analysis_session  # noqa: E402
from app.services.session_store import SessionStore  # noqa: E402

API = "/api/v1/analysis"


def _session(sheets):
    return analysis_session.criar_sessao(sheets)


class TestSheetWithoutFullLoad:
    def test_membership_and_page_do_not_read_whole_sheet(self):
        session = _session({"aba": pd.DataFrame({"k": range(100)})})
        with mock.patch.object(SessionStore, "ler_aba_versionada", side_effect=AssertionError("aba inteira lida")):
            assert "aba" in session.sheets
            assert "outra" not in session.sheets
            resp = TestClient(app).get(f"{API}/sheet/{session.session_id}/aba", params={"page": 2})
        assert resp.status_code == 200, resp.text
        assert resp.json()["total_rows"] == 100

    def test_task_checks_columns_without_reading_sheet(self):
        session = _session({"aba": pd.DataFrame({"k": ["NP_1"]})})
        with mock.patch.object(SessionStore, "ler_aba_versionada", side_effect=AssertionError("aba inteira lida")):
            missing = TestClient(app).post(f"{API}/run-id-mapping", json={
                "session_id": session.session_id, "sheet_name": "aba", "col_origin": "nao_existe"})
        assert missing.status_code == 400


class TestLiteralSearch:
    def test_underscore_and_percent_are_not_wildcards(self):
        df = pd.DataFrame({"k": ["NP_0001", "NPX0001", "50%", "500"]})
        session = _session({"aba": df})
        assert [r["k"] for r in session.get_sheet_data("aba", search="NP_0001")["data"]] == ["NP_0001"]
        assert [r["k"] for r in session.get_sheet_data("aba", search="50%")["data"]] == ["50%"]


class TestRoutesOffEventLoop:
    def test_slow_route_does_not_block_others(self):
        session = _session({"aba": pd.DataFrame({"k": [1]})})
        real = analysis.obter_sessao

        def slow(*a, **k):
            time.sleep(1.0)
            return real(*a, **k)

        async def measure():
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
                start = time.monotonic()
                # A exportacao entra primeiro; a consulta rapida e disparada junto
                slow_request = asyncio.create_task(client.get(f"{API}/download/{session.session_id}"))
                await asyncio.sleep(0)
                await client.get(f"{API}/capabilities")
                fast_elapsed = time.monotonic() - start
                return (await slow_request).status_code, fast_elapsed

        with mock.patch.object(analysis, "obter_sessao", side_effect=slow):
            status, fast_elapsed = asyncio.run(measure())
        assert status == 200
        # Com a exportacao no event loop a outra resposta esperaria o segundo inteiro
        assert fast_elapsed < 0.5


class TestHiddenColumnsOnExport:
    def test_mixed_case_sheet_exports_without_hidden_columns(self):
        session = _session({"Compare_X": pd.DataFrame({"a": [1], "b": [2]})})
        client = TestClient(app)
        resp = client.post(f"{API}/toggle-columns", json={
            "session_id": session.session_id, "sheet_name": "Compare_X", "hidden_columns": ["b"]})
        assert resp.status_code == 200
        exported = client.get(f"{API}/download/{session.session_id}")
        worksheet = openpyxl.load_workbook(io.BytesIO(exported.content)).active
        assert [c.value for c in worksheet[1]] == ["a"]
