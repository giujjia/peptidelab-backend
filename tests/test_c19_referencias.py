"""Referencias fixas durante o Job (Q06), conjunto misto pausado (Q06b) e readiness na troca (N06)"""
import os
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import health  # noqa: E402
from app.core import references  # noqa: E402
from app.core.sync_database import sync_engine  # noqa: E402
from app.main import app  # noqa: E402
from app.processors import dispatch  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.scripts import setup_references  # noqa: E402
from tests.test_operations import HEAD, _escrever_referencias  # noqa: E402


class TestReferenciasFixasDuranteOJob:
    def _preparar(self, tmp_path, monkeypatch):
        atual, staging = tmp_path / "atual", tmp_path / "staging"
        atual.mkdir()
        staging.mkdir()
        monkeypatch.setattr(setup_references, "REFERENCE_DIR", str(atual))
        monkeypatch.setattr(setup_references, "PREVIOUS_DIR", str(atual / ".previous"))
        for f in references.REFERENCE_FILES.values():
            (atual / f).write_text("antigo")
            (staging / f).write_text("novo")
        return atual, staging

    def test_publicacao_espera_o_job_que_esta_lendo(self, tmp_path, monkeypatch):
        atual, staging = self._preparar(tmp_path, monkeypatch)
        lidos, liberar, lendo = [], threading.Event(), threading.Event()

        def processador(entrada, ref_nm, nm_cds, *saidas):
            # Le o RNA, espera a publicacao comecar e so entao le o CDS
            lidos.append(Path(ref_nm).read_text())
            lendo.set()
            liberar.wait(5)
            lidos.append(Path(nm_cds).read_text())
            for s in saidas:
                Path(s).write_text("")
            return {"aceitas": 0, "rejeitadas": []}

        procs = {MutationType.frameshift: processador}
        job = threading.Thread(target=dispatch.executar, args=(
            MutationType.frameshift, "entrada", str(tmp_path / "saida"), procs,
            str(atual / references.REFERENCE_FILES["refseq_proteins"]),
            str(atual / references.REFERENCE_FILES["refseq_rna"]),
            str(atual / references.REFERENCE_FILES["nm_cds_positions"])))
        job.start()
        assert lendo.wait(5)
        pub = threading.Thread(target=setup_references.publicar, args=(str(staging), "nova", {}))
        pub.start()
        time.sleep(0.5)
        # Publicacao pausou os consumidores e espera o Job terminar antes de trocar
        assert references.publicacao_em_andamento(str(atual))
        assert (atual / references.REFERENCE_FILES["nm_cds_positions"]).read_text() == "antigo"
        liberar.set()
        job.join(5)
        pub.join(10)
        assert lidos == ["antigo", "antigo"]
        assert (atual / references.REFERENCE_FILES["nm_cds_positions"]).read_text() == "novo"
        assert not references.publicacao_em_andamento(str(atual))


class TestConjuntoMisto:
    def _publicar_com_falha(self, tmp_path, monkeypatch):
        atual, staging = TestReferenciasFixasDuranteOJob()._preparar(tmp_path, monkeypatch)
        original = setup_references.os.replace
        chamadas = []

        def replace(a, b):
            chamadas.append(1)
            if len(chamadas) == 2:
                raise OSError("falha de I/O sintetica")
            return original(a, b)

        with mock.patch.object(setup_references.os, "replace", side_effect=replace), \
                mock.patch.object(setup_references.shutil, "copy2", side_effect=OSError("restauracao falhou")):
            with pytest.raises(OSError):
                setup_references.publicar(str(staging), "nova", {})
        return atual

    def test_restauracao_que_falha_mantem_os_consumidores_pausados(self, tmp_path, monkeypatch):
        atual = self._publicar_com_falha(tmp_path, monkeypatch)
        assert references.referencias_inconsistentes(str(atual))
        # Diferente da marca de troca, o estado inconsistente nao expira
        antigo = time.time() - 10 * references.PUBLISHING_FLAG_STALE_SECONDS
        os.utime(atual / references.INCONSISTENT_FLAG, (antigo, antigo))
        assert references.publicacao_em_andamento(str(atual))

    def test_publicacao_completa_libera_o_conjunto(self, tmp_path, monkeypatch):
        atual = self._publicar_com_falha(tmp_path, monkeypatch)
        staging = tmp_path / "staging2"
        staging.mkdir()
        for f in references.REFERENCE_FILES.values():
            (staging / f).write_text("novo")
        setup_references.publicar(str(staging), "nova2", {})
        assert not references.publicacao_em_andamento(str(atual))


class TestReadinessDuranteATroca:
    def teardown_method(self):
        with sync_engine.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS alembic_version"))

    @pytest.mark.parametrize("marca", [references.PUBLISHING_FLAG, references.INCONSISTENT_FLAG])
    def test_marca_de_troca_ou_inconsistencia_responde_503(self, tmp_path, marca):
        with sync_engine.begin() as c:
            c.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            c.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": HEAD})
        _escrever_referencias(str(tmp_path))
        caminho = lambda nome: os.path.join(str(tmp_path), references.REFERENCE_FILES[nome])  # noqa: E731
        cliente = TestClient(app)
        with mock.patch.object(health, "REFERENCE_DIR", str(tmp_path)), \
                mock.patch.object(health, "reference_path", caminho):
            assert cliente.get("/health/ready").status_code == 200
            (tmp_path / marca).write_text("x")
            resp = cliente.get("/health/ready")
        assert resp.status_code == 503
        assert resp.json()["references_publishing"] is True
