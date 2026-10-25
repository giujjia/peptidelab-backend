"""Variantes em proteina: WT validado (I05), delins de intervalo (I54), bordas N-terminais (I55)
e referencia ausente no indel (I56). Esperados calculados a mao sobre M + 9xA + R"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from Bio import SeqIO

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.missense import process_missense  # noqa: E402
from app.processors.indel import process_indel  # noqa: E402

PROTEINA = "MAAAAAAAAAR"  # posicoes: 1=M, 2..10=A, 11=R


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "np.fasta").write_text(f">NP_1.1 a\n{PROTEINA}\n>NP_2.1 b\nMCCCCCCCCCK\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _rodar(self, funcao, linhas):
        entrada = self.d / "in.txt"
        entrada.write_text("\n".join(linhas) + "\n")
        out = [str(self.d / n) for n in ("o.fasta", "o.tsv", "o_dbf.fasta")]
        resumo = funcao(str(entrada), str(self.d / "np.fasta"), *out)
        rel = pd.read_csv(out[1], sep="\t")
        dbf = [(r.id, str(r.seq)) for r in SeqIO.parse(out[2], "fasta")]
        return rel, dbf, resumo


class TestMissenseWT(_Base):
    def test_wt_incompativel_rejeitado(self):
        rel, _, resumo = self._rodar(process_missense, ["NP_1:p.Trp5Val"])
        self.assertEqual(len(rel), 0)
        self.assertEqual(resumo["aceitas"], 0)
        self.assertEqual(len(resumo["rejeitadas"]), 1)
        self.assertIn("WT", resumo["rejeitadas"][0][1])

    def test_wt_compativel_aceito(self):
        rel, _, resumo = self._rodar(process_missense, ["NP_1:p.Ala5Gly"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MAAAGAAAAAR"])
        self.assertEqual(resumo["aceitas"], 1)

    def test_wt_codigo_de_uma_letra(self):
        rel, _, _ = self._rodar(process_missense, ["NP_1:p.A5G"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MAAAGAAAAAR"])

    def test_posicao_fora_da_proteina_rejeitada(self):
        rel, _, resumo = self._rodar(process_missense, ["NP_1:p.Ala50Gly"])
        self.assertEqual(len(rel), 0)
        self.assertEqual(len(resumo["rejeitadas"]), 1)

    def test_proteina_ausente_rejeitada_com_motivo(self):
        _, _, resumo = self._rodar(process_missense, ["NP_9:p.Ala5Gly"])
        self.assertEqual(len(resumo["rejeitadas"]), 1)


class TestIndel(_Base):
    def test_delins_de_intervalo_substitui_toda_a_faixa(self):
        # Ala3..Ala5 (3 residuos) viram Gly: M A G + 5xA + R
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Ala3_Ala5delinsGly"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MAGAAAAAR"])

    def test_delins_de_um_residuo(self):
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Ala3delinsGlyGly"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MAGGAAAAAAAR"])

    def test_delecao_da_primeira_posicao(self):
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Met1del"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["AAAAAAAAAR"])

    def test_delecao_de_intervalo_no_inicio(self):
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Met1_Ala2del"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["AAAAAAAAR"])

    def test_delecao_interna_inalterada(self):
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Ala5del"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MAAAAAAAAR"])
        self.assertEqual(rel["ReferencePeptide"].tolist(), [PROTEINA])

    def test_insercao_na_primeira_posicao(self):
        rel, _, _ = self._rodar(process_indel, ["NP_1:p.Met1_Ala2insGly"])
        self.assertEqual(rel["PeptideSequence"].tolist(), ["MGAAAAAAAAAR"])

    def test_referencia_ausente_nao_gera_registro_vazio(self):
        _, dbf, resumo = self._rodar(process_indel, ["NP_1:p.Ala5del", "NP_9:p.Ala5del"])
        self.assertEqual(dbf, [("NP_1", "MAAAAAAAAR")])
        self.assertEqual(len(resumo["rejeitadas"]), 1)

    def test_wt_incompativel_rejeitado(self):
        rel, _, resumo = self._rodar(process_indel, ["NP_1:p.Trp5del"])
        self.assertEqual(len(rel), 0)
        self.assertIn("WT", resumo["rejeitadas"][0][1])

    def test_intervalo_fora_da_proteina_rejeitado(self):
        rel, _, resumo = self._rodar(process_indel, ["NP_1:p.Ala5_Ala40del"])
        self.assertEqual(len(rel), 0)
        self.assertEqual(len(resumo["rejeitadas"]), 1)

    def test_dbfinal_agrupa_por_proteina_sem_registro_vazio(self):
        _, dbf, _ = self._rodar(process_indel, ["NP_1:p.Ala5del", "NP_2:p.Cys5del"])
        self.assertEqual([i for i, _ in dbf], ["NP_1", "NP_2"])
        self.assertTrue(all(s for _, s in dbf))


if __name__ == "__main__":
    unittest.main()
