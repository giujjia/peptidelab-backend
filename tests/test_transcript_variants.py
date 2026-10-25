"""Variantes em transcrito: dup/ins com bases reais (I06), CDS na base 1 (I57)
e uma unica versao NM por linha (I58). Esperados calculados a mao"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from Bio import SeqIO

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.frameshift import aplicar_hgvs_cdna, process_frameshift  # noqa: E402
from app.processors.stoploss import process_stoploss  # noqa: E402


class TestAplicarCdna(unittest.TestCase):
    def test_casos(self):
        casos = [
            ("ATGCCC", 0, "c.2dup", "ATTGCCC"),
            ("ATGCCC", 0, "c.2dupT", "ATTGCCC"),
            ("ATGCCC", 0, "c.2_3dup", "ATGTGCCC"),
            ("ATGCCC", 0, "c.2_3insC", "ATCGCCC"),
            ("ATGCCC", 0, "c.4del", "ATGCC"),
            ("ATGCCC", 0, "c.4delC", "ATGCC"),
            ("ATGCCC", 0, "c.4_5del", "ATGC"),
            ("ATGCCC", 0, "c.2_3delinsAA", "AAACCC"),
            ("ATGCCC", 0, "c.4C>G", "ATGGCC"),
            ("CATGCCC", 1, "c.2dup", "CATTGCCC"),
            ("CATGCCC", 1, "c.1del", "CTGCCC"),
        ]
        for seq, orf, hgvs, esperado in casos:
            with self.subTest(hgvs=hgvs, orf=orf):
                resultado = aplicar_hgvs_cdna(seq, orf, hgvs)
                self.assertIsNotNone(resultado)
                self.assertEqual(resultado[0], esperado)

    def test_bases_declaradas_divergentes_rejeitadas(self):
        for hgvs in ("c.4delA", "c.2dupA", "c.4A>G", "c.2_3delAAinsT"):
            with self.subTest(hgvs=hgvs):
                self.assertIsNone(aplicar_hgvs_cdna("ATGCCC", 0, hgvs))

    def test_coordenadas_invalidas_rejeitadas(self):
        for hgvs in ("c.0del", "c.3_2del", "c.9del", "c.2_4insA"):
            with self.subTest(hgvs=hgvs):
                self.assertIsNone(aplicar_hgvs_cdna("ATGCCC", 0, hgvs))


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def _escrever(self, nome, conteudo):
        p = self.d / nome
        p.write_text(conteudo)
        return str(p)

    def _frameshift(self, fasta, cds, linhas):
        entrada = self._escrever("in.txt", "\n".join(linhas) + "\n")
        out = [str(self.d / n) for n in ("f.fasta", "f_in.fasta", "f_ext.fasta")]
        resumo = process_frameshift(entrada, self._escrever("nm.fasta", fasta), self._escrever("cds.tsv", cds), *out)
        proteinas = {Path(p).stem: [str(r.seq) for r in SeqIO.parse(p, "fasta")] for p in out}
        return proteinas, resumo


class TestCdsPrimeiraBase(_Base):
    def test_cds_iniciando_na_base_1_equivale_a_cds_deslocada(self):
        # ATG AAA TAA com c.4A>G: ATG GAA TAA -> ME (inframe)
        p1, _ = self._frameshift(">NM_1.1\nATGAAATAA\n", "NM_1.1\tNP_1\t1\t9\n", ["NM_1.1:c.4A>G"])
        p2, _ = self._frameshift(">NM_1.1\nCATGAAATAA\n", "NM_1.1\tNP_1\t2\t10\n", ["NM_1.1:c.4A>G"])
        self.assertEqual(p1, p2)
        self.assertEqual(p1["f_in"], ["ME"])

    def test_cds_fora_do_transcrito_rejeitada(self):
        p, resumo = self._frameshift(">NM_1.1\nATGAAATAA\n", "NM_1.1\tNP_1\t1\t90\n", ["NM_1.1:c.4A>G"])
        self.assertEqual(sum(len(v) for v in p.values()), 0)
        self.assertEqual(len(resumo["rejeitadas"]), 1)


class TestVersoesNM(_Base):
    FASTA = ">NM_1.1 v1\nCATGAAAGGGTAA\n>NM_1.2 v2\nCATGCCCGGGTAA\n"
    CDS = "NM_1.1\tNP_1\t2\t13\nNM_1.2\tNP_1\t2\t13\n"

    def test_versao_pedida_e_usada_sem_fundir(self):
        # v1 sem o 4o nucleotideo: ATG AAG GGT AA -> MKG
        p, resumo = self._frameshift(self.FASTA, self.CDS, ["NM_1.1:c.4del"])
        self.assertEqual(p["f"], ["MKG"])
        self.assertEqual(resumo["substituicoes"], [])

    def test_outra_versao_tambem_isolada(self):
        # v2 sem o 4o nucleotideo: ATG CCG GGT AA -> MPG
        p, _ = self._frameshift(self.FASTA, self.CDS, ["NM_1.2:c.4del"])
        self.assertEqual(p["f"], ["MPG"])

    def test_versao_ausente_usa_mais_recente_e_registra(self):
        p, resumo = self._frameshift(self.FASTA, self.CDS, ["NM_1.5:c.4del"])
        self.assertEqual(p["f"], ["MPG"])
        self.assertEqual(len(resumo["substituicoes"]), 1)
        self.assertIn("NM_1.5", resumo["substituicoes"][0][1])
        self.assertIn("NM_1.2", resumo["substituicoes"][0][1])

    def test_sem_versao_usa_mais_recente_sem_registrar_substituicao(self):
        p, resumo = self._frameshift(self.FASTA, self.CDS, ["NM_1:c.4del"])
        self.assertEqual(p["f"], ["MPG"])
        self.assertEqual(resumo["substituicoes"], [])

    def test_cds_sem_versao_vale_para_qualquer_versao(self):
        p, _ = self._frameshift(self.FASTA, "NM_1\tNP_1\t2\t13\n", ["NM_1.1:c.4del"])
        self.assertEqual(p["f"], ["MKG"])

    def test_stoploss_usa_uma_unica_versao(self):
        # v1 e v2 diferem no peptideo antes do stop; ambos K + 8 aa + TAA + GCT GCT TAA
        cds1 = "ATGAAA" + "GCT" * 8 + "TAA"
        cds2 = "ATGAAA" + "GGT" * 8 + "TAA"
        fasta = f">NM_1.1\n{cds1}GCTGCTTAA\n>NM_1.2\n{cds2}GCTGCTTAA\n"
        cds = f"NM_1.1\tNP_1\t1\t{len(cds1)}\nNM_1.2\tNP_1\t1\t{len(cds2)}\n"
        stop = len(cds1) - 2
        entrada = self._escrever("in.txt", f"NM_1.2:c.{stop}T>C\n")
        out = [str(self.d / "s.fasta"), str(self.d / "s.tsv")]
        process_stoploss(entrada, self._escrever("nm.fasta", fasta), self._escrever("cds.tsv", cds), *out)
        rel = pd.read_csv(out[1], sep="\t")
        self.assertEqual(rel["PeptideSequence"].tolist(), ["GGGGGGGGQAA"])


if __name__ == "__main__":
    unittest.main()
