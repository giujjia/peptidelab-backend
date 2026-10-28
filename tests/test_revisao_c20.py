"""P2 e P3 da auditoria de 27/10/2026 corrigidos no C20"""
import asyncio
import io
import json
import os
import sys
import uuid
from types import SimpleNamespace
from unittest import mock

import openpyxl
import pandas as pd
import pytest
from fastapi import HTTPException, UploadFile
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from starlette.datastructures import Headers

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import analysis, jobs  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.models.job import Job  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.services import analysis_limits, analysis_session, compare_service, storage  # noqa: E402
from app.services.job_lifecycle import JobLifecycleService  # noqa: E402
from app.services.job_summary import gravar_resumo, ler_resumo  # noqa: E402


@pytest.fixture
def sessoes(tmp_path, monkeypatch):
    monkeypatch.setattr(analysis_session, "SESSIONS_DIR", str(tmp_path / "sessions"))
    return tmp_path


def _upload(conteudo: bytes, nome: str = "entrada.txt", tipo: str = "text/plain") -> UploadFile:
    return UploadFile(file=io.BytesIO(conteudo), filename=nome, headers=Headers({"content-type": tipo}))


class TestExclusaoDeSessaoComTarefa:
    """Q09"""

    def test_exclusao_espera_a_tarefa_em_criacao_e_responde_409(self, sessoes):
        sid = analysis_session.criar_sessao({"a": pd.DataFrame({"k": [1]})}).session_id

        async def criar():
            async with AsyncSessionLocal() as db:
                async with analysis_limits.vaga_de_tarefa(db, None, sid):
                    # Exclusao chega enquanto a tarefa ainda nao foi gravada
                    await asyncio.sleep(0.05)
                    return await compare_service.criar_task(db, sid, "a", "a", "k")

        async def excluir():
            await asyncio.sleep(0.01)
            async with AsyncSessionLocal() as db:
                try:
                    return await analysis.delete_session(sid, user_id=None, db=db)
                except HTTPException as e:
                    return e.status_code

        async def executar():
            return await asyncio.gather(criar(), excluir())

        task_id, exclusao = asyncio.run(executar())
        assert exclusao == 409
        assert analysis_session.sessao_existe(sid)
        assert task_id

    def test_sessao_excluida_nao_recebe_tarefa(self, sessoes):
        sid = analysis_session.criar_sessao({"a": pd.DataFrame({"k": [1]})}).session_id
        analysis_session.remover_sessao(sid)

        async def executar():
            async with AsyncSessionLocal() as db:
                with pytest.raises(HTTPException) as erro:
                    async with analysis_limits.vaga_de_tarefa(db, None, sid):
                        await compare_service.criar_task(db, sid, "a", "a", "k")
                n = (await db.execute(select(func.count()).select_from(AsyncTask)
                                      .where(AsyncTask.session_id == sid))).scalar_one()
            return erro.value.status_code, n

        assert asyncio.run(executar()) == (404, 0)

    def test_sessao_sem_tarefa_e_excluida(self, sessoes):
        sid = analysis_session.criar_sessao({"a": pd.DataFrame({"k": [1]})}).session_id

        async def executar():
            async with AsyncSessionLocal() as db:
                return await analysis.delete_session(sid, user_id=None, db=db)

        assert asyncio.run(executar()) == {"success": True}
        assert not analysis_session.sessao_existe(sid)


class TestNomeDaAbaNova:
    """Q10"""

    def test_nome_ocupado_depois_da_checagem_nao_e_sobrescrito(self, sessoes):
        s = analysis_session.criar_sessao({"intersect_a_b": pd.DataFrame({"v": ["primeira"]})})
        # Simula a checagem feita antes da outra comparacao gravar
        with mock.patch.object(analysis_session.DiskSheetsCache, "__contains__", lambda self, k: False):
            nome = s.sheets.criar_aba_livre("intersect_a_b", pd.DataFrame({"v": ["segunda"]}))
        assert nome == "intersect_a_b_1"
        relida = analysis_session.obter_sessao(s.session_id)
        assert relida.sheets["intersect_a_b"]["v"].tolist() == ["primeira"]
        assert relida.sheets["intersect_a_b_1"]["v"].tolist() == ["segunda"]

    def test_nome_livre_e_usado_direto(self, sessoes):
        s = analysis_session.criar_sessao({"a": pd.DataFrame({"v": [1]})})
        assert s.sheets.criar_aba_livre("crossval_a", pd.DataFrame({"v": [2]})) == "crossval_a"
