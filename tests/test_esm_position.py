"""Posicao ESM fracionaria ou invalida rejeitada com diagnostico por linha (I69)"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import analysis_session, esm_service  # noqa: E402


class TestEsmPosition(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patches = [
            mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions")),
            mock.patch.object(esm_service, "_obter_status_db", return_value="running"),
            mock.patch.object(esm_service, "_atualizar"),
            mock.patch.object(esm_service, "get_predictor"),
        ]
        for p in self.patches:
            p.start()
        self.pred = esm_service.get_predictor.return_value
        self.pred.predict.return_value = 0.5

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _rodar(self, posicoes):
        df = pd.DataFrame({"seq": ["MEEPQ"] * len(posicoes), "pos": posicoes,
                           "old": ["E"] * len(posicoes), "new": ["A"] * len(posicoes)})
        sess = analysis_session.criar_sessao({"s": df})
        esm_service.run_esm_analysis("t", sess.session_id, "s", "seq", "pos", "old", "new")
        return analysis_session.obter_sessao(sess.session_id).sheets["s"]

    def test_fracionaria_rejeitada_sem_truncar(self):
        res = self._rodar([2.7, 2.0, "3", "x", None])
        # Apenas 2.0 e "3" chegam ao modelo, nunca a posicao truncada 2
        chamadas = [c.args[1] for c in self.pred.predict.call_args_list]
        self.assertEqual(chamadas, [2, 3])
        self.assertEqual(res["Esm1vScore"].isna().tolist(), [True, False, False, True, True])
        notas = res["Esm1vNote"].tolist()
        self.assertIn("2.7", notas[0])
        self.assertTrue(pd.isna(notas[1]) or notas[1] == "")
        self.assertIn("x", notas[3])

    def test_erro_biologico_registrado_na_nota(self):
        self.pred.predict.side_effect = ValueError("WT divergente")
        res = self._rodar([2])
        self.assertIn("WT divergente", res["Esm1vNote"].iloc[0])

    def test_rerun_without_rejection_drops_old_note(self):
        # Nota de uma execucao anterior nao pode acompanhar o escore novo (Q11)
        df = pd.DataFrame({"seq": ["MEEPQ"], "pos": [2], "old": ["E"], "new": ["A"],
                           "Esm1vNote": ["WT divergente antigo"]})
        sess = analysis_session.criar_sessao({"s": df})
        esm_service.run_esm_analysis("t", sess.session_id, "s", "seq", "pos", "old", "new")
        res = analysis_session.obter_sessao(sess.session_id).sheets["s"]
        self.assertEqual(res["Esm1vScore"].tolist(), [0.5])
        self.assertNotIn("Esm1vNote", res.columns)


if __name__ == "__main__":
    unittest.main()
