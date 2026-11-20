"""Regras do crossval R1/R2 (I18) e multiplas origens no mapeamento (I19)"""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import analysis_session  # noqa: E402
from app.services import compare_service  # noqa: E402


class TestCrossvalRules(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(Path(self.tmp.name) / "sessions"))
        self.patch.start()
        self.estados = []
        self.patch_upd = mock.patch.object(compare_service, "_atualizar",
                                           side_effect=lambda tid, **kw: self.estados.append(kw))
        self.patch_upd.start()

    def tearDown(self):
        self.patch_upd.stop()
        self.patch.stop()
        self.tmp.cleanup()

    def _rodar(self, df_a, df_b, dbpep=None, margem=0.0, tau=None, higher=True):
        session = analysis_session.criar_sessao({"r1": df_a, "r2": df_b})
        if dbpep is not None:
            session.dbpepmutref = dbpep
        compare_service.run_cross_validate("t", session.session_id, "r1", "r2", ["Scan"], "Score", "Score",
                                           margem, higher, tau)
        final = self.estados[-1]
        self.assertEqual(final.get("status"), "done", self.estados)
        return analysis_session.obter_sessao(session.session_id).sheets[final["nova_aba"]]

    def test_score_textual_ordenado_numericamente(self):
        # Mesmo espectro com scores "9" e "10": o melhor candidato e 10
        df_a = pd.DataFrame({"Scan": [1], "Score": ["1"]})
        df_b = pd.DataFrame({"Scan": [1, 1], "Score": ["9", "10"], "Pep": ["P9", "P10"]})
        res = self._rodar(df_a, df_b)
        self.assertEqual(res["Pep"].tolist(), ["P10"])

    def test_referencias_repetidas_nao_multiplicam_alvo_e_usam_a_melhor(self):
        df_a = pd.DataFrame({"Scan": [1, 1], "Score": [0.2, 0.6]})
        df_b = pd.DataFrame({"Scan": [1], "Score": [0.5]})
        # Contra a melhor referencia (0.6) o alvo 0.5 nao valida
        res = self._rodar(df_a, df_b)
        self.assertEqual(len(res), 0)

    def test_alvo_supera_a_melhor_referencia_uma_linha(self):
        df_a = pd.DataFrame({"Scan": [1, 1], "Score": [0.2, 0.6]})
        df_b = pd.DataFrame({"Scan": [1], "Score": [0.9]})
        res = self._rodar(df_a, df_b)
        self.assertEqual(len(res), 1)

    def test_sem_referencia_explicito_e_metricas_vazias(self):
        df_a = pd.DataFrame({"Scan": [2], "Score": [0.5]})
        df_b = pd.DataFrame({"Scan": [1, 2], "Score": [0.9, 0.9]})
        res = self._rodar(df_a, df_b).set_index("Scan")
        self.assertEqual(res.loc[1, "Reference_Status"], "without_reference")
        self.assertEqual(res.loc[2, "Reference_Status"], "with_reference")
        self.assertTrue(pd.isna(res.loc[1, "Score_Ratio"]) or res.loc[1, "Score_Ratio"] == "")
        self.assertNotEqual(res.loc[2, "Score_Ratio"], 0)

    def test_loci_vazio_por_decoy_nao_passa_com_referencia(self):
        df_a = pd.DataFrame({"Scan": [1], "Score": [0.1], "TheProteinLocci": ["NP_1"]})
        df_b = pd.DataFrame({"Scan": [1], "Score": [0.9], "TheProteinLocci": ["decoy_NP_1"]})
        self.assertEqual(len(self._rodar(df_a, df_b)), 0)

    def test_loci_com_intersecao_passa(self):
        df_a = pd.DataFrame({"Scan": [1], "Score": [0.1], "TheProteinLocci": ["NP_1.2|NP_9"]})
        df_b = pd.DataFrame({"Scan": [1], "Score": [0.9], "TheProteinLocci": ["NP_1.1"]})
        self.assertEqual(len(self._rodar(df_a, df_b)), 1)

    def test_tau_aplicado(self):
        df_a = pd.DataFrame({"Scan": [1, 2], "Score": [0.1, 0.1]})
        df_b = pd.DataFrame({"Scan": [1, 2], "Score": [0.7, 0.98]})
        self.assertEqual(len(self._rodar(df_a, df_b, tau=0.95)), 1)
        self.estados.clear()
        self.assertEqual(len(self._rodar(df_a, df_b, tau=0.5)), 2)

    def test_mapeamento_com_coluna_sufixada_e_multiplas_origens(self):
        df_a = pd.DataFrame({"Scan": [1], "Score": [0.1], "PeptideSequence": ["WILDK"]})
        df_b = pd.DataFrame({"Scan": [1], "Score": [0.9], "PeptideSequence": ["MUTPEPK"]})
        dbpep = pd.DataFrame({
            "ProteinID": ["NP_1", "NP_2", "NP_1"],
            "SNP": ["rs1", "rs2", "rs1"],
            "PeptideSequence": ["MUTPEPK", "MUTPEPK", "MUTPEPK"],
        })
        res = self._rodar(df_a, df_b, dbpep=dbpep)
        self.assertEqual(res["Protein_ID_Mapped"].tolist(), ["NP_1|NP_2"])
        self.assertEqual(res["SNP_ID_Mapped"].tolist(), ["rs1|rs2"])


if __name__ == "__main__":
    unittest.main()
