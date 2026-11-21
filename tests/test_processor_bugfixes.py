"""Testes de regressao para correcoes de bugs concretos nos processadores"""
import os
import sys
from pathlib import Path

import pandas as pd
from Bio import SeqIO

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.frameshift import process_frameshift  # noqa: E402
from app.processors.indel import process_indel  # noqa: E402
from app.processors.missense import process_missense  # noqa: E402
from app.processors.stoploss import process_stoploss  # noqa: E402
from app.processors.utils import digest_tryptic, translate_orf  # noqa: E402


def _run_protein_processor(tmp_path, fn, fasta_text, lines):
    fasta = tmp_path / "np.fasta"
    inp = tmp_path / "in.txt"
    fasta.write_text(fasta_text)
    inp.write_text("\n".join(lines) + "\n")
    out_fa = str(tmp_path / "out.fasta")
    out_tsv = str(tmp_path / "out.tsv")
    out_dbf = str(tmp_path / "out_dbf.fasta")
    summary = fn(str(inp), str(fasta), out_fa, out_tsv, out_dbf)
    fa_peps = [str(r.seq) for r in SeqIO.parse(out_fa, "fasta")]
    dbf_recs = [(r.id, str(r.seq)) for r in SeqIO.parse(out_dbf, "fasta")]
    rel = pd.read_csv(out_tsv, sep="\t")
    return summary, fa_peps, rel, dbf_recs


class TestDigestAndTranslateUtils:
    def test_digest_tryptic_cleaves_after_rk_even_before_proline(self):
        peps = digest_tryptic("MAAAKPAAARCCC")
        assert peps == [("MAAAK", 0), ("PAAAR", 5), ("CCC", 10)]

    def test_translate_orf_keeps_ambiguous_codon_as_x(self):
        # ATG AAA NNN GCT TAA -> MKXA
        assert translate_orf("ATGAAANNNGCTTAA", 0) == "MKXA"


class TestMissenseFixes:
    def test_gain_of_tryptic_site_keeps_full_wt_reference_peptide(self, tmp_path):
        # WT peptideo: MAAAAAAAAAAAAAAAR (17 aa); p.Ala8Arg gera MAAAAAAR (8 aa)
        seq = "M" + "A" * 15 + "R"
        summary, fa_peps, rel, _ = _run_protein_processor(
            tmp_path, process_missense, f">NP_1.1\n{seq}\n", ["NP_1.1:p.Ala8Arg"]
        )
        assert summary["aceitas"] == 1
        assert fa_peps == ["MAAAAAAR"]
        assert rel["ReferencePeptide"].tolist() == [seq]

    def test_unsorted_input_merges_dbf_headers_by_protein(self, tmp_path):
        fasta = ">NP_1.1\nMAAAAAAAAAR\n>NP_2.1\nMCCCCCCCCCK\n"
        lines = ["NP_1.1:p.Ala5Gly", "NP_2.1:p.Cys5Val", "NP_1.1:p.Ala6Val"]
        summary, _, _, dbf = _run_protein_processor(tmp_path, process_missense, fasta, lines)
        assert summary["aceitas"] == 3
        assert [prot for prot, _ in dbf] == ["NP_1", "NP_2"]
        assert dbf[0][1] == "MAAAGAAAAARMAAAAVAAAAR"

    def test_rejects_isobaric_leu_ile_substitutions(self, tmp_path):
        fasta = ">NP_1.1\nMAAAALAAAIR\n"
        lines = ["NP_1.1:p.Leu6Ile", "NP_1.1:p.Ile10Leu"]
        summary, fa_peps, rel, dbf = _run_protein_processor(tmp_path, process_missense, fasta, lines)
        assert summary["aceitas"] == 0
        assert fa_peps == []
        assert len(rel) == 0
        assert dbf == []
        assert all("isobaric Leu/Ile" in motivo for _, motivo in summary["rejeitadas"])

    def test_separates_multiple_non_tryptic_cterm_or_nonsense_peptides_in_dbf(self, tmp_path):
        # Duas mutacoes nonsense (sem R/K final) + uma missense normal (com R final) na mesma proteina
        fasta = ">NP_1.1\nMAAAAAAAAAAAR\n"
        lines = ["NP_1.1:p.Ala10Ter", "NP_1.1:p.Ala11Ter", "NP_1.1:p.Ala5Gly"]
        summary, _, _, dbf = _run_protein_processor(tmp_path, process_missense, fasta, lines)
        assert summary["aceitas"] == 3
        # Bloco principal termina no primeiro nonsense; segundo nonsense ganha entrada separada
        assert dbf == [
            ("NP_1", "MAAAGAAAAAAARMAAAAAAAA"),
            ("NP_1", "MAAAAAAAAA"),
        ]


class TestIndelFixes:
    def test_inserted_rk_emits_separate_peptides_even_when_sum_exceeds_35(self, tmp_path):
        # 20 aa + insercao K entre pos 20 e 21 + 19 aa + R -> 21 aa + 20 aa (soma 41 > 35)
        seq = "M" + "A" * 19 + "C" * 19 + "R"
        summary, fa_peps, rel, _ = _run_protein_processor(
            tmp_path, process_indel, f">NP_1.1\n{seq}\n", ["NP_1.1:p.Ala20_Cys21insLys"]
        )
        expected_1 = "M" + "A" * 19 + "K"
        expected_2 = "C" * 19 + "R"
        assert summary["aceitas"] == 1
        assert fa_peps == [expected_1, expected_2]
        assert rel["PeptideSequence"].tolist() == [expected_1, expected_2]
        assert rel["Position"].tolist() == [1, 22]

    def test_inserted_rk_under_35_total_is_not_glued_in_output_fasta(self, tmp_path):
        # 9 aa + K inserido + 9 aa + R -> 10 aa e 10 aa (soma 20 <= 35)
        seq = "M" + "A" * 8 + "C" * 9 + "R"
        summary, fa_peps, rel, _ = _run_protein_processor(
            tmp_path, process_indel, f">NP_1.1\n{seq}\n", ["NP_1.1:p.Ala9_Cys10insLys"]
        )
        assert summary["aceitas"] == 1
        assert fa_peps == ["MAAAAAAAAK", "CCCCCCCCCR"]
        assert rel["PeptideSequence"].tolist() == ["MAAAAAAAAK", "CCCCCCCCCR"]
        assert rel["Position"].tolist() == [1, 11]

    def test_lowercase_reference_sequence_is_normalized(self, tmp_path):
        seq = "maaaaaaaaar"
        summary, fa_peps, _, _ = _run_protein_processor(
            tmp_path, process_indel, f">NP_1.1\n{seq}\n", ["NP_1.1:p.Ala5del"]
        )
        assert summary["aceitas"] == 1
        assert fa_peps == ["MAAAAAAAAR"]

    def test_asterisk_stop_in_delins_is_accepted(self, tmp_path):
        seq = "MAAAAAAAAAAR"
        summary, fa_peps, _, _ = _run_protein_processor(
            tmp_path, process_indel, f">NP_1.1\n{seq}\n", ["NP_1.1:p.Ala10delins*"]
        )
        assert summary["aceitas"] == 1
        assert fa_peps == ["MAAAAAAAA"]

    def test_trypsin_p_and_unsorted_dbf_grouping(self, tmp_path):
        fasta = ">NP_1.1\nMAAAKPAAAAAAAR\n>NP_2.1\nMCCCCCCCCCK\n"
        lines = ["NP_1.1:p.Ala8del", "NP_2.1:p.Cys5del", "NP_1.1:p.Ala9del"]
        summary, fa_peps, _, dbf = _run_protein_processor(tmp_path, process_indel, fasta, lines)
        assert summary["aceitas"] == 3
        assert fa_peps[0] == "PAAAAAAR"
        assert [prot for prot, _ in dbf] == ["NP_1", "NP_2"]


class TestStoplossFixes:
    def test_emits_multiple_peptides_in_3utr_extension(self, tmp_path):
        # CDS: M + K + A*7 + TAA; extensao: Q + K + C*8 + TAA -> AAAAAAAQK (9 aa) e CCCCCCCC (8 aa)
        cds = "ATGAAA" + "GCT" * 7 + "TAA"
        utr = "AAA" + "TGC" * 8 + "TAA"
        (tmp_path / "nm.fasta").write_text(f">NM_1.1\n{cds}{utr}\n")
        (tmp_path / "cds.tsv").write_text(f"NM_1.1\tNP_1.1\t1\t{len(cds)}\n")
        stop_pos = len(cds) - 2
        (tmp_path / "in.txt").write_text(f"NM_1.1:c.{stop_pos}T>C\n")
        out_fa = str(tmp_path / "s.fasta")
        out_tsv = str(tmp_path / "s.tsv")
        summary = process_stoploss(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                   str(tmp_path / "cds.tsv"), out_fa, out_tsv)
        assert summary["aceitas"] == 1
        fa_peps = [str(r.seq) for r in SeqIO.parse(out_fa, "fasta")]
        rel = pd.read_csv(out_tsv, sep="\t", keep_default_na=False)
        assert fa_peps == ["AAAAAAAQK", "CCCCCCCC"]
        assert rel["PeptideSequence"].tolist() == ["AAAAAAAQK", "CCCCCCCC"]
        assert rel["ReferencePeptide"].tolist() == ["AAAAAAA", ""]

    def test_works_without_rk_before_stop_codon(self, tmp_path):
        cds = "ATG" + "GCT" * 7 + "TAA"
        utr = "GCTGCTTAA"
        (tmp_path / "nm.fasta").write_text(f">NM_1.1\n{cds}{utr}\n")
        (tmp_path / "cds.tsv").write_text(f"NM_1.1\tNP_1.1\t1\t{len(cds)}\n")
        stop_pos = len(cds) - 2
        (tmp_path / "in.txt").write_text(f"NM_1.1:c.{stop_pos}T>C\n")
        out_fa = str(tmp_path / "s.fasta")
        out_tsv = str(tmp_path / "s.tsv")
        summary = process_stoploss(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                   str(tmp_path / "cds.tsv"), out_fa, out_tsv)
        assert summary["aceitas"] == 1
        rel = pd.read_csv(out_tsv, sep="\t")
        assert rel["PeptideSequence"].tolist() == ["MAAAAAAAQAA"]
        assert rel["Position"].tolist() == [1]

    def test_rejects_variant_outside_stop_codon(self, tmp_path):
        cds = "ATGAAA" + "GCT" * 7 + "TAA"
        (tmp_path / "nm.fasta").write_text(f">NM_1.1\n{cds}GCTTAA\n")
        (tmp_path / "cds.tsv").write_text(f"NM_1.1\tNP_1.1\t1\t{len(cds)}\n")
        (tmp_path / "in.txt").write_text("NM_1.1:c.7G>A\n")
        summary = process_stoploss(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                   str(tmp_path / "cds.tsv"), str(tmp_path / "s.fasta"), str(tmp_path / "s.tsv"))
        assert summary["aceitas"] == 0
        assert "outside the stop codon" in summary["rejeitadas"][0][1]


class TestFrameshiftFixes:
    def _run(self, tmp_path, fasta, cds, lines):
        (tmp_path / "nm.fasta").write_text(fasta)
        (tmp_path / "cds.tsv").write_text(cds)
        (tmp_path / "in.txt").write_text("\n".join(lines) + "\n")
        outs = [str(tmp_path / n) for n in ("f.fa", "in.fa", "ext.fa")]
        summary = process_frameshift(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                     str(tmp_path / "cds.tsv"), *outs)
        seqs = [str(r.seq) for p in outs for r in SeqIO.parse(p, "fasta")]
        return summary, seqs

    def test_rejects_variant_in_3utr_outside_cds(self, tmp_path):
        summary, seqs = self._run(
            tmp_path, ">NM_1.1\nATGAAATAAACCGGG\n", "NM_1.1\tNP_1\t1\t9\n", ["NM_1.1:c.11del"]
        )
        assert summary["aceitas"] == 0
        assert seqs == []

    def test_rejects_synonymous_inframe_variant(self, tmp_path):
        # AAA -> AAG continua Lys
        summary, seqs = self._run(
            tmp_path, ">NM_1.1\nATGAAATAA\n", "NM_1.1\tNP_1\t1\t9\n", ["NM_1.1:c.6A>G"]
        )
        assert summary["aceitas"] == 0
        assert seqs == []

    def test_rejects_empty_protein_on_position_1_stop(self, tmp_path):
        # ATG -> TAG no codon 1 gera proteina vazia
        summary, seqs = self._run(
            tmp_path, ">NM_1.1\nATGAAATAA\n", "NM_1.1\tNP_1\t1\t9\n", ["NM_1.1:c.1_2delinsTA"]
        )
        assert summary["aceitas"] == 0
        assert seqs == []
