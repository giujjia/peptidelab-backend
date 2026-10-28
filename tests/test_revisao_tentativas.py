"""Arquivos por tentativa do Processor (revisao Ponytail de 27/10/2026, I26)"""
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


def _job_processando(attempts, **campos):
    jid = uuid.uuid4()
    with SyncSessionLocal() as db:
        db.add(Job(id=jid, user_id=uuid.uuid4(), mutation_type=MutationType.missense, input_mode="text",
                   input_text="sintetico", status=JobStatus.PROCESSING, attempts=attempts, **campos))
        db.commit()
    return jid


def _executar_escrevendo(conteudo):
    def executar(tipo, entrada, base, *a):
        Path(base + "_output.fasta").write_text(conteudo)
        Path(base + "_summary.json").write_text(json.dumps({"accepted": 1, "rejected": 0}))
        return {"fasta": base + "_output.fasta"}, {}
    return executar


class TestArquivosPorTentativa:
    def test_tentativa_antiga_nao_altera_arquivo_da_tentativa_nova(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEST_STORAGE_PATH", str(tmp_path))
        jid = _job_processando(attempts=2)
        # Tentativa 2 conclui e publica; a 1, liberada antes pelo reaper, termina depois
        with mock.patch.object(job_runner.dispatch, "executar", side_effect=_executar_escrevendo("resultado_da_tentativa_2")):
            job_runner.run_job_by_id(str(jid), attempt=2)
        with mock.patch.object(job_runner.dispatch, "executar", side_effect=_executar_escrevendo("obsoleto_da_tentativa_1")):
            job_runner.run_job_by_id(str(jid), attempt=1)
        with SyncSessionLocal() as db:
            publicado = Path(db.get(Job, jid).output_fasta_path)
        assert publicado.read_text() == "resultado_da_tentativa_2"
        # Arquivos da tentativa sem posse nao ficam para tras
        assert not list((tmp_path / "outputs").glob(f"{jid}_a1_*"))

    def test_dona_publica_os_proprios_caminhos_e_resumo(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TEST_STORAGE_PATH", str(tmp_path))
        jid = _job_processando(attempts=3)
        with mock.patch.object(job_runner.dispatch, "executar", side_effect=_executar_escrevendo("da_tentativa_3")):
            job_runner.run_job_by_id(str(jid), attempt=3)
        with SyncSessionLocal() as db:
            job = db.get(Job, jid)
            assert job.status == JobStatus.COMPLETED
            assert job.output_fasta_path.endswith(f"{jid}_a3_output.fasta")
            assert caminho_resumo(job).endswith(f"{jid}_a3_summary.json")
            assert ler_resumo(job) == {"accepted": 1, "rejected": 0}

    def test_job_antigo_sem_tentativa_continua_achando_o_resumo(self):
        job = Job(id=uuid.uuid4(), output_fasta_path="/x/abc_output.fasta")
        assert caminho_resumo(job) == "/x/abc_summary.json"
