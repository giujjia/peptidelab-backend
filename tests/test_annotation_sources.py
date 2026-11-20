"""Multiplas origens em anotacoes (I19) e referencia de genes indisponivel (I68)"""
import io
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402
from app.services import analysis_session, gene_lookup, id_mapping_service  # noqa: E402


def _criar_referencia(caminho, genes=(), ids=()):
    conn = sqlite3.connect(caminho)
    conn.execute("CREATE TABLE gene_symbols (accession TEXT PRIMARY KEY, accession_base TEXT, symbol TEXT)")
    conn.execute("CREATE TABLE id_mapping (uniprot_id TEXT, target_db TEXT, target_id TEXT)")
    conn.executemany("INSERT INTO gene_symbols VALUES (?, ?, ?)", genes)
    conn.executemany("INSERT INTO id_mapping VALUES (?, 'RefSeq', ?)", ids)
    conn.commit()
    conn.close()


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.ref = str(self.d / "id_mappings.db")
        self.patches = [
            mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.d / "sessions")),
            mock.patch.object(gene_lookup, "DB_PATH", self.ref),
            mock.patch.object(id_mapping_service, "DB_PATH", self.ref),
        ]
        for p in self.patches:
            p.start()
        gene_lookup._gene_cache.clear()
        self.client = TestClient(app)

    def tearDown(self):
        for p in self.patches:
            p.stop()
        gene_lookup._gene_cache.clear()
        self.tmp.cleanup()

    def _sessao(self, df):
        conteudo = df.to_csv(index=False).encode()
        resp = self.client.post("/api/v1/analysis/upload", files=[("files", ("t.csv", io.BytesIO(conteudo), "text/csv"))])
        self.assertEqual(resp.status_code, 200, resp.text)
        return resp.json()["session_id"]


class TestMultiplasOrigens(_Base):
    def test_add_protein_id_lista_todas_as_proteinas(self):
        sid = self._sessao(pd.DataFrame({"Peptide": ["PEPK", "SOLOK"]}))
        sessao = analysis_session.obter_sessao(sid)
        sessao.dbpepmutref = pd.DataFrame({
            "ProteinID": ["NP_1", "NP_2", "NP_1", "NP_3"],
            "PeptideSequence": ["PEPK", "PEPK", "PEPK", "SOLOK"],
        })
        sessao.connected_job_id = "job"
        resp = self.client.post("/api/v1/analysis/add-protein-id",
                                json={"session_id": sid, "target_sheet": "data", "target_sequence_column": "Peptide"})
        self.assertEqual(resp.status_code, 200, resp.text)
        mapa = {l["Peptide"]: l["TheProteinLocci"] for l in resp.json()["data"]["data"]}
        self.assertEqual(mapa, {"PEPK": "NP_1|NP_2", "SOLOK": "NP_3"})

    def test_id_mapping_lista_todos_os_uniprot(self):
        _criar_referencia(self.ref, ids=[("P1", "NP_1"), ("P2", "NP_1"), ("P1", "NP_1"), ("P9", "NP_9")])
        sid = self._sessao(pd.DataFrame({"acc": ["NP_1.3", "NP_9", "NP_0"]}))
        with mock.patch.object(id_mapping_service, "_atualizar"):
            id_mapping_service.run_id_mapping("t", sid, "data", "acc")
        df = analysis_session.obter_sessao(sid).sheets["data"]
        self.assertEqual(df["UniProt_ID"].tolist(), ["P1|P2", "P9", "Not Found"])

    def test_gene_pela_base_lista_simbolos_distintos(self):
        _criar_referencia(self.ref, genes=[("NM_1.1", "NM_1", "GA"), ("NM_1.2", "NM_1", "GB")])
        res = gene_lookup.lookup_gene_symbols_batch(["NM_1.9", "NM_1.2"])
        self.assertEqual(res["NM_1.9"], "GA|GB")
        self.assertEqual(res["NM_1.2"], "GB")


class TestReferenciaGenes(_Base):
    def _add_genes(self, sid):
        return self.client.post("/api/v1/analysis/add-genes",
                                json={"session_id": sid, "sheet_name": "data", "target_column": "acc"})

    def test_referencia_ausente_responde_503_e_preserva_anotacao(self):
        sid = self._sessao(pd.DataFrame({"acc": ["NP_1"], "Gene": ["GA"]}))
        resp = self._add_genes(sid)
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(analysis_session.obter_sessao(sid).sheets["data"]["Gene"].tolist(), ["GA"])

    def test_schema_invalido_responde_503(self):
        sqlite3.connect(self.ref).close()
        sid = self._sessao(pd.DataFrame({"acc": ["NP_1"], "Gene": ["GA"]}))
        self.assertEqual(self._add_genes(sid).status_code, 503)
        self.assertEqual(analysis_session.obter_sessao(sid).sheets["data"]["Gene"].tolist(), ["GA"])

    def test_id_nao_encontrado_continua_na(self):
        _criar_referencia(self.ref, genes=[("NP_1", "NP_1", "GA")])
        sid = self._sessao(pd.DataFrame({"acc": ["NP_1", "NP_404"]}))
        resp = self._add_genes(sid)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(analysis_session.obter_sessao(sid).sheets["data"]["Gene"].tolist(), ["GA", "N/A"])

    def test_cache_invalidado_quando_referencia_muda(self):
        _criar_referencia(self.ref, genes=[("NP_1", "NP_1", "ANTIGO")])
        self.assertEqual(gene_lookup.lookup_gene_symbols_batch(["NP_1"])["NP_1"], "ANTIGO")
        os.remove(self.ref)
        _criar_referencia(self.ref, genes=[("NP_1", "NP_1", "NOVO"), ("NP_2", "NP_2", "X")])
        os.utime(self.ref, (os.path.getatime(self.ref), os.path.getmtime(self.ref) + 10))
        self.assertEqual(gene_lookup.lookup_gene_symbols_batch(["NP_1"])["NP_1"], "NOVO")


if __name__ == "__main__":
    unittest.main()
