"""Limites da revisao Ponytail de 27/10/2026: vaga de tarefa (I11), volume do Compare, regex com prazo, cota com reserva (I25) e exportacao sem formula"""
import asyncio
import io
import json
import os
import sqlite3
import sys
import time
import uuid
from pathlib import Path
from unittest import mock

import openpyxl
import pandas as pd
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import func, select

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import analysis, jobs  # noqa: E402
from app.core import references  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.scripts import setup_references  # noqa: E402
from app.services import analysis_limits, analysis_session, compare_service, gene_lookup  # noqa: E402
from app.services.job_summary import caminho_resumo, ler_resumo  # noqa: E402
from app.worker import job_runner  # noqa: E402


class TestVagaDeTarefa:
    def test_duas_submissoes_simultaneas_respeitam_limite_de_uma(self, tmp_path, monkeypatch):
        monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
        sid = analysis_session.criar_sessao({"a": pd.DataFrame({"chave": [1]})}).session_id

        async def enviar():
            async with AsyncSessionLocal() as db:
                try:
                    async with analysis_limits.vaga_de_tarefa(db, None, sid):
                        # Concorrente chega enquanto esta ainda nao gravou a tarefa
                        await asyncio.sleep(0.05)
                        return await compare_service.criar_task(db, sid, "a", "b", "chave")
                except HTTPException as e:
                    return e.status_code

        async def executar():
            resultados = await asyncio.gather(enviar(), enviar())
            async with AsyncSessionLocal() as db:
                n = (await db.execute(select(func.count()).select_from(AsyncTask)
                                      .where(AsyncTask.session_id == sid))).scalar_one()
            return resultados, n

        resultados, n = asyncio.run(executar())
        assert n == settings.TASKS_MAX_ACTIVE_GUEST_SESSION == 1
        assert 429 in resultados


class TestVolumeDoCompare:
    def test_cruzamento_previsto_acima_do_limite_nao_e_executado(self, tmp_path, monkeypatch):
        monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
        monkeypatch.setattr(settings, "ANALYSIS_MAX_ROWS", 500)
        s = analysis_session.criar_sessao({"a": pd.DataFrame({"k": ["x"] * 100, "a": range(100)}),
                                           "b": pd.DataFrame({"k": ["x"] * 100, "b": range(100)})})
        estados = []
        with mock.patch.object(compare_service, "_atualizar", side_effect=lambda tid, **kw: estados.append(kw)):
            compare_service.run_compare(str(uuid.uuid4()), s.session_id, "a", "b", "k")
        assert estados[-1]["status"] == "error"
        assert "10000 rows" in estados[-1]["error"]
        assert "intersect_a_b" not in s.sheets

    def test_previsao_igual_ao_merge(self):
        a = pd.Series(["x", "x", "y", None, "z"])
        b = pd.Series(["x", "y", "y", None, "w"])
        real = len(pd.merge(a.to_frame("k"), b.to_frame("k"), on="k"))
        assert compare_service.linhas_do_cruzamento(a, b) == real == 5


class TestRegexComPrazo:
    def test_padrao_catastrofico_e_interrompido(self):
        padrao = analysis._compilar_padrao("(a|aa)+$")
        inicio = time.perf_counter()
        with pytest.raises(analysis.RegexLenta):
            analysis._linhas_que_casam(pd.Series(["a" * 40 + "!"] * 3), padrao)
        assert time.perf_counter() - inicio < 1.0

    def test_padrao_da_revisao_termina_rapido(self):
        padrao = analysis._compilar_padrao("(a+)+$")
        inicio = time.perf_counter()
        analysis._linhas_que_casam(pd.Series(["a" * 23 + "!"]), padrao)
        assert time.perf_counter() - inicio < 0.1

    def test_rota_responde_400_sem_alterar_a_aba(self, tmp_path, monkeypatch):
        monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
        s = analysis_session.criar_sessao({"t": pd.DataFrame({"p": ["a" * 40 + "!"] * 2})})
        resp = TestClient(app).post("/api/v1/analysis/remove-contaminants", json={
            "session_id": s.session_id, "sheet_name": "t", "target_column": "p", "keyword": "(a|aa)+$"})
        assert resp.status_code == 400
        assert "too long" in resp.json()["detail"]
        assert len(analysis_session.obter_sessao(s.session_id).sheets["t"]) == 2

    def test_padrao_normal_continua_funcionando(self):
        padrao = analysis._compilar_padrao("^cont_")
        assert analysis._linhas_que_casam(pd.Series(["CONT_1", "x", None]), padrao).tolist() == [True, False, False]


class TestCotaComReserva:
    def test_entrada_que_estouraria_a_cota_com_a_reserva_e_recusada(self, monkeypatch):
        monkeypatch.setattr(settings, "USER_STORAGE_QUOTA", 100)
        uid = uuid.uuid4()

        async def executar():
            async with AsyncSessionLocal() as db:
                with pytest.raises(HTTPException) as erro:
                    await jobs.create_job(mutation_type=MutationType.missense, input_mode="text", input_text="a" * 60,
                                          file=None, user_id=uid, db=db)
                assert erro.value.status_code == 400
                assert await jobs.get_user_storage_usage(uid, db) <= settings.USER_STORAGE_QUOTA

        asyncio.run(executar())

    def test_entrada_que_cabe_com_a_reserva_e_aceita(self, monkeypatch):
        monkeypatch.setattr(settings, "USER_STORAGE_QUOTA", 100)
        uid = uuid.uuid4()

        async def executar():
            async with AsyncSessionLocal() as db:
                await jobs.create_job(mutation_type=MutationType.missense, input_mode="text", input_text="a" * 25,
                                      file=None, user_id=uid, db=db)
                assert await jobs.get_user_storage_usage(uid, db) == 100

        asyncio.run(executar())


class TestExportacao:
    def test_texto_com_sinal_igual_sai_como_texto(self, tmp_path, monkeypatch):
        monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
        s = analysis_session.criar_sessao({"dados": pd.DataFrame({"nota": ["=1+1", "ok"], "n": [1.5, 2]})})
        resp = TestClient(app).get(f"/api/v1/analysis/download/{s.session_id}")
        planilha = openpyxl.load_workbook(io.BytesIO(resp.content), data_only=False)["dados"]
        assert (planilha["A2"].value, planilha["A2"].data_type) == ("=1+1", "s")
        assert planilha["B2"].data_type == "n"

    def test_busca_da_exportacao_e_literal(self, tmp_path, monkeypatch):
        monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
        s = analysis_session.criar_sessao({"dados": pd.DataFrame({"p": ["a.b", "axb"]})})
        resp = TestClient(app).get(f"/api/v1/analysis/download/{s.session_id}", params={"search": "a.b"})
        planilha = openpyxl.load_workbook(io.BytesIO(resp.content))["dados"]
        assert [c.value for c in planilha["A"]][1:] == ["a.b"]
