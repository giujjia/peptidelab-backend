"""Publicacao reversivel de referencias com consumidores pausados (revisao Ponytail de 27/10/2026, I28)"""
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


class TestPublicacaoReversivel:
    def _preparar(self, tmp_path, monkeypatch):
        atual = tmp_path / "atual"
        staging = tmp_path / "staging"
        atual.mkdir()
        staging.mkdir()
        monkeypatch.setattr(setup_references, "REFERENCE_DIR", str(atual))
        monkeypatch.setattr(setup_references, "PREVIOUS_DIR", str(atual / ".previous"))
        for f in setup_references.REFERENCE_FILES.values():
            (atual / f).write_text("antigo")
            (staging / f).write_text("novo")
        (atual / setup_references.MANIFEST_FILE).write_text('{"release":"antiga"}')
        return atual, staging

    def test_falha_na_segunda_troca_restaura_o_conjunto_anterior(self, tmp_path, monkeypatch):
        atual, staging = self._preparar(tmp_path, monkeypatch)
        original = setup_references.os.replace
        chamadas = []

        def replace(a, b):
            chamadas.append(1)
            if len(chamadas) == 2:
                raise OSError("falha de I/O sintetica")
            return original(a, b)

        with mock.patch.object(setup_references.os, "replace", side_effect=replace):
            with pytest.raises(OSError):
                setup_references.publicar(str(staging), "nova", {})
        conteudos = {f: (atual / f).read_text() for f in setup_references.REFERENCE_FILES.values()}
        assert set(conteudos.values()) == {"antigo"}, conteudos
        assert json.loads((atual / setup_references.MANIFEST_FILE).read_text())["release"] == "antiga"
        assert not references.publicacao_em_andamento(str(atual))

    def test_consumidores_pausados_durante_a_troca(self, tmp_path, monkeypatch):
        atual, staging = self._preparar(tmp_path, monkeypatch)
        visto = []
        original = setup_references.os.replace

        def replace(a, b):
            visto.append(references.publicacao_em_andamento(str(atual)))
            return original(a, b)

        with mock.patch.object(setup_references.os, "replace", side_effect=replace):
            setup_references.publicar(str(staging), "nova", {})
        assert visto and all(visto)
        assert not references.publicacao_em_andamento(str(atual))

    def test_consulta_de_genes_recusa_durante_a_troca(self, tmp_path, monkeypatch):
        banco = tmp_path / "id_mappings.db"
        conn = sqlite3.connect(banco)
        conn.execute("CREATE TABLE gene_symbols (accession TEXT PRIMARY KEY, accession_base TEXT, symbol TEXT)")
        conn.execute("INSERT INTO gene_symbols VALUES ('NP_1', 'NP_1', 'GA')")
        conn.commit()
        conn.close()
        monkeypatch.setattr(gene_lookup, "DB_PATH", str(banco))
        gene_lookup._gene_cache.clear()
        assert gene_lookup._obter_simbolo_gene_db("NP_1") == "GA"
        (tmp_path / references.PUBLISHING_FLAG).write_text("nova")
        gene_lookup._gene_cache.clear()
        with pytest.raises(gene_lookup.GeneReferenceUnavailable):
            gene_lookup._obter_simbolo_gene_db("NP_1")

    def test_visitante_recebe_503_durante_a_troca(self, monkeypatch):
        monkeypatch.setattr(jobs, "publicacao_em_andamento", lambda: True)
        resp = TestClient(app).post("/api/v1/jobs/guest", data={"mutation_type": "missense", "input_mode": "text",
                                                                 "input_text": "NP_1:p.A2V"})
        assert resp.status_code == 503
