"""Operacao: bootstrap com migracoes (I27), publicacao atomica de referencias (I28) e health sem vazamento (I35)"""
import asyncio
import fcntl
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from sqlalchemy import text

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.api.routes import health  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.references import REFERENCE_FILES, MANIFEST_FILE  # noqa: E402
from app.core.sync_database import sync_engine  # noqa: E402
from app.main import app, bootstrap_database  # noqa: E402
from app.scripts import setup_references as setup  # noqa: E402
from app.scripts.builders import build_refseq_proteins  # noqa: E402

HEAD = "c05a1b2c3d4e"


class TestBootstrap(unittest.TestCase):
    def tearDown(self):
        with sync_engine.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS alembic_version"))

    def test_startup_aplica_migracoes_e_e_idempotente(self):
        asyncio.run(bootstrap_database())
        asyncio.run(bootstrap_database())
        with sync_engine.connect() as c:
            versoes = [r[0] for r in c.execute(text("SELECT version_num FROM alembic_version"))]
        self.assertEqual(versoes, [HEAD])

    def test_migracoes_podem_ser_desligadas(self):
        with mock.patch("app.main.settings.RUN_MIGRATIONS_ON_STARTUP", False):
            asyncio.run(bootstrap_database())
        with sync_engine.connect() as c:
            existe = c.execute(text("SELECT name FROM sqlite_master WHERE name='alembic_version'")).first()
        self.assertIsNone(existe)


def _escrever_referencias(base, n=5, marca="novo"):
    """Conjunto sintetico com n registros por componente"""
    base = Path(base)
    base.mkdir(parents=True, exist_ok=True)
    (base / REFERENCE_FILES["refseq_proteins"]).write_text("".join(f">NP_{i}.1 {marca}\nMK\n" for i in range(n)))
    (base / REFERENCE_FILES["refseq_rna"]).write_text("".join(f">NM_{i}.1 {marca}\nATG\n" for i in range(n)))
    (base / REFERENCE_FILES["nm_cds_positions"]).write_text("NM\tNP\tCDS_start\tCDS_end\torigem\n" + "".join(f"NM_{i}.1\tNP_{i}.1\t1\t3\tx\n" for i in range(n)))
    (base / REFERENCE_FILES["nm_np"]).write_text("".join(f"NM_{i}\tNP_{i}\n" for i in range(n)))
    db = base / REFERENCE_FILES["id_mappings"]
    if db.exists():
        db.unlink()
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE gene_symbols (accession TEXT PRIMARY KEY, accession_base TEXT, symbol TEXT)")
    conn.execute("CREATE TABLE id_mapping (uniprot_id TEXT, target_db TEXT, target_id TEXT)")
    conn.executemany("INSERT INTO gene_symbols VALUES (?, ?, ?)", [(f"NM_{i}.1", f"NM_{i}", f"G{i}") for i in range(n)])
    conn.executemany("INSERT INTO id_mapping VALUES (?, 'RefSeq', ?)", [(f"P{i}", f"NP_{i}") for i in range(n)])
    conn.commit()
    conn.close()


class TestPublicacaoDeReferencias(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dados = Path(self.tmp.name) / "data"
        self.dados.mkdir()
        self.patches = [
            mock.patch.object(setup, "REFERENCE_DIR", str(self.dados)),
            mock.patch.object(setup, "PREVIOUS_DIR", str(self.dados / ".previous")),
            mock.patch.object(setup, "LOCK_FILE", str(self.dados / ".references.lock")),
            mock.patch.object(setup, "MINIMOS", {k: 3 for k in setup.MINIMOS}),
        ]
        for p in self.patches:
            p.start()
        self.n = 5
        self.falhar_em = None

        def construir_falso(destino):
            # Mesma ordem das etapas reais; uma etapa pode falhar no meio
            if self.falhar_em == "id_mapping":
                _escrever_referencias(destino, self.n)
                raise RuntimeError("stream do idmapping interrompido")
            _escrever_referencias(destino, self.n)

        self.construir = mock.patch.object(setup, "construir", side_effect=construir_falso)
        self.construir.start()

    def tearDown(self):
        self.construir.stop()
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _publicado(self, nome):
        return (self.dados / REFERENCE_FILES[nome]).read_text()

    def test_conjunto_valido_e_publicado_com_manifesto_e_anterior_preservado(self):
        _escrever_referencias(self.dados, 5, marca="antigo")
        self.assertEqual(setup.main(), 0)
        self.assertIn("novo", self._publicado("refseq_proteins"))
        manifesto = json.loads((self.dados / MANIFEST_FILE).read_text())
        self.assertEqual(manifesto["counts"]["id_mapping"], 5)
        self.assertEqual(set(manifesto["sha256"]), set(REFERENCE_FILES))
        self.assertIn("antigo", (self.dados / ".previous" / REFERENCE_FILES["refseq_proteins"]).read_text())
        self.assertFalse([p for p in self.dados.iterdir() if p.name.startswith(".staging-")])

    def test_falha_em_qualquer_etapa_mantem_o_conjunto_publicado(self):
        _escrever_referencias(self.dados, 5, marca="antigo")
        self.falhar_em = "id_mapping"
        self.assertEqual(setup.main(), 1)
        self.assertIn("antigo", self._publicado("refseq_proteins"))
        self.assertFalse((self.dados / MANIFEST_FILE).exists())
        self.assertFalse([p for p in self.dados.iterdir() if p.name.startswith(".staging-")])

    def test_queda_grande_de_contagem_e_recusada_salvo_force(self):
        self.n = 10
        self.assertEqual(setup.main(), 0)
        self.n = 5
        self.assertEqual(setup.main(), 1)
        self.assertEqual(json.loads((self.dados / MANIFEST_FILE).read_text())["counts"]["refseq_rna"], 10)
        self.assertEqual(setup.main(force=True), 0)
        self.assertEqual(json.loads((self.dados / MANIFEST_FILE).read_text())["counts"]["refseq_rna"], 5)

    def test_abaixo_do_minimo_nao_publica(self):
        self.n = 2
        self.assertEqual(setup.main(), 1)
        self.assertFalse((self.dados / MANIFEST_FILE).exists())

    def test_execucao_concorrente_recusada(self):
        with open(self.dados / ".references.lock", "w") as trava:
            fcntl.flock(trava, fcntl.LOCK_EX)
            self.assertEqual(setup.main(), 2)

    def test_download_com_falha_interrompe_o_builder(self):
        destino = Path(self.tmp.name) / "tmp_proteins"
        with mock.patch.object(build_refseq_proteins, "DATA_DIR", str(destino)), \
                mock.patch.object(build_refseq_proteins, "get_remote_last_modified", side_effect=OSError("sem rede")), \
                mock.patch("urllib.request.urlopen", side_effect=OSError("conexao resetada")):
            with self.assertRaises(Exception):
                build_refseq_proteins.download_if_needed("human.1.protein.faa.gz")
        self.assertFalse((destino / "human.1.protein.faa.gz").exists())


class TestHealth(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app)

    def tearDown(self):
        app.dependency_overrides.clear()
        with sync_engine.begin() as c:
            c.execute(text("DROP TABLE IF EXISTS alembic_version"))

    def test_falha_do_banco_nao_expoe_a_excecao(self):
        class BancoFora:
            async def execute(self, *a, **k):
                raise RuntimeError("senha=segredo host=db-interno")

        async def db_fora():
            yield BancoFora()

        app.dependency_overrides[get_db] = db_fora
        resp = self.client.get("/health")
        self.assertEqual(resp.status_code, 503)
        self.assertNotIn("segredo", resp.text)
        self.assertNotIn("db-interno", resp.text)

    def test_prontidao_exige_schema_e_referencias(self):
        resp = self.client.get("/health/ready")
        self.assertEqual(resp.status_code, 503)
        corpo = resp.json()
        self.assertTrue(corpo["database"])
        self.assertFalse(corpo["schema"])

        with sync_engine.begin() as c:
            c.execute(text("CREATE TABLE alembic_version (version_num VARCHAR(32) NOT NULL)"))
            c.execute(text("INSERT INTO alembic_version VALUES (:v)"), {"v": HEAD})
        with tempfile.TemporaryDirectory() as d:
            _escrever_referencias(d)
            with mock.patch.object(health, "REFERENCE_DIR", d), \
                    mock.patch.object(health, "reference_path", lambda nome: os.path.join(d, REFERENCE_FILES[nome])):
                pronto = self.client.get("/health/ready")
        self.assertEqual(pronto.status_code, 200, pronto.text)
        self.assertTrue(all(pronto.json()["references"].values()))


if __name__ == "__main__":
    unittest.main()
