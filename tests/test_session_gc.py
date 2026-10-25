"""Limpeza de sessoes nao apaga sessao valida por erro transitorio (I66)"""
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import analysis_session  # noqa: E402


class TestSessionGarbageCollection(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sessions = Path(self.tmp.name) / "sessions"
        self.sessions.mkdir()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.sessions))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _nova_sessao(self):
        session = analysis_session.criar_sessao({"aba": pd.DataFrame({"x": [1]})})
        return session.session_id, self.sessions / f"{session.session_id}.db"

    def test_sessao_bloqueada_nao_e_removida(self):
        sid, caminho = self._nova_sessao()
        trava = sqlite3.connect(caminho)
        trava.execute("BEGIN EXCLUSIVE")
        try:
            analysis_session.limpar_sessoes_expiradas()
            self.assertTrue(caminho.exists())
        finally:
            trava.rollback()
            trava.close()
        self.assertIsNotNone(analysis_session.obter_sessao(sid))

    def test_sessao_bloqueada_e_expirada_e_removida_depois_de_liberada(self):
        sid, caminho = self._nova_sessao()
        analysis_session.obter_sessao(sid).last_accessed_at = time.time() - analysis_session.SESSION_TTL - 10
        trava = sqlite3.connect(caminho)
        trava.execute("BEGIN EXCLUSIVE")
        try:
            analysis_session.limpar_sessoes_expiradas()
            self.assertTrue(caminho.exists())
        finally:
            trava.rollback()
            trava.close()
        analysis_session.limpar_sessoes_expiradas()
        self.assertFalse(caminho.exists())

    def test_arquivo_corrompido_e_removido(self):
        sid, caminho = self._nova_sessao()
        caminho.write_bytes(b"isto nao e um banco sqlite" * 100)
        analysis_session.limpar_sessoes_expiradas()
        self.assertFalse(caminho.exists())

    def test_erro_inesperado_preserva_sessao(self):
        _, caminho = self._nova_sessao()
        with mock.patch.object(analysis_session.AnalysisSession, "last_accessed_at",
                               new_callable=mock.PropertyMock, side_effect=OSError("disco")):
            analysis_session.limpar_sessoes_expiradas()
        self.assertTrue(caminho.exists())

    def test_valida_preservada_e_expirada_removida(self):
        sid_ok, caminho_ok = self._nova_sessao()
        sid_old, caminho_old = self._nova_sessao()
        analysis_session.obter_sessao(sid_old).last_accessed_at = time.time() - analysis_session.SESSION_TTL - 10
        analysis_session.limpar_sessoes_expiradas()
        self.assertTrue(caminho_ok.exists())
        self.assertFalse(caminho_old.exists())


if __name__ == "__main__":
    unittest.main()
