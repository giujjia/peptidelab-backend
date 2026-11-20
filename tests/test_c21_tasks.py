"""Revisao integral de 31/10/2026 (C21): sequencia do ESM em maiusculas (V09) e ID Mapping
com cancelamento e acesso sem versao (V10, V19)"""
import os
import sqlite3
import sys
from unittest import mock

import pandas as pd
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import analysis_session, esm_service, id_mapping_service  # noqa: E402


def _session(sheets):
    return analysis_session.criar_sessao(sheets)


class TestEsmSequence:
    def test_lowercase_residues_reach_model_in_uppercase(self):
        session = _session({"s": pd.DataFrame({"seq": ["meepq"], "pos": [2], "old": ["E"], "new": ["A"]})})
        with mock.patch.object(esm_service, "_obter_status_db", return_value="running"), \
                mock.patch.object(esm_service, "_atualizar", return_value=True), \
                mock.patch.object(esm_service, "get_predictor") as pred:
            pred.return_value.predict.return_value = 0.5
            esm_service.run_esm_analysis("t", session.session_id, "s", "seq", "pos", "old", "new")
        assert pred.return_value.predict.call_args.args[0] == "MEEPQ"


class TestIdMapping:
    @pytest.fixture
    def mapping_db(self, tmp_path, monkeypatch):
        path = tmp_path / "id_mappings.db"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE id_mapping (uniprot_id TEXT, target_db TEXT, target_id TEXT)")
        conn.execute("CREATE INDEX idx_target_id ON id_mapping(target_id)")
        conn.executemany("INSERT INTO id_mapping VALUES (?, 'RefSeq', ?)",
                         [("P04637", "NP_000537.3"), ("Q99999", "NP_0005370.1"), ("Q88888", "NP_000537-1")])
        conn.commit()
        conn.close()
        monkeypatch.setattr(id_mapping_service, "DB_PATH", str(path))
        return path

    def _run(self, values):
        session = _session({"s": pd.DataFrame({"id": values})})
        with mock.patch.object(id_mapping_service, "_atualizar", return_value=True):
            id_mapping_service.run_id_mapping("t", session.session_id, "s", "id")
        return analysis_session.obter_sessao(session.session_id).sheets["s"]["UniProt_ID"].tolist()

    def test_accession_without_or_with_other_version_finds_uniprot(self, mapping_db):
        assert self._run(["NP_000537.3", "NP_000537", "NP_000537.2", "NP_000538", ""]) == \
            ["P04637", "P04637", "P04637", "Not Found", "Not Found"]

    def test_repeated_accessions_use_local_cache(self, mapping_db):
        lookups = []
        real = id_mapping_service._uniprot_for
        with mock.patch.object(id_mapping_service, "_uniprot_for", side_effect=lambda c, o: (lookups.append(o), real(c, o))[1]):
            res = self._run(["NP_000537"] * 5)
        assert res == ["P04637"] * 5
        assert len(lookups) == 1

    def test_cancellation_stops_lookup(self, mapping_db):
        session = _session({"s": pd.DataFrame({"id": [f"NP_{i}" for i in range(2500)]})})
        lookups = []
        real = id_mapping_service._uniprot_for

        def count(cursor, origin):
            lookups.append(origin)
            return real(cursor, origin)

        # Status running gravado; a primeira gravacao de progresso encontra a task cancelada
        updates = iter([True, False])
        with mock.patch.object(id_mapping_service, "_atualizar", side_effect=lambda *a, **k: next(updates)), \
                mock.patch.object(id_mapping_service, "_uniprot_for", side_effect=count):
            id_mapping_service.run_id_mapping("t", session.session_id, "s", "id")
        assert len(lookups) == 1000
        assert "UniProt_ID" not in analysis_session.obter_sessao(session.session_id).sheets["s"].columns
