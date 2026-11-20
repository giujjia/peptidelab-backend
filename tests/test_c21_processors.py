"""Revisao integral de 31/10/2026 (C21): processadores com codigos validados, aceitas so com
peptideo, posicao pelo proprio casamento (V15, V16, V17) e rsID separado por espaco (V30)"""
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.indel import process_indel  # noqa: E402
from app.processors.missense import process_missense  # noqa: E402
from app.processors.stoploss import process_stoploss  # noqa: E402
from app.processors.utils import parse_hgvs_input_line  # noqa: E402


# Peptidos tripticos: MAAAAAAAAAK (1-11), CDEFGHILMNQSTVWYACDEFR (12-33), GHILMNQSTVWY (34-45)
PROTEIN = "MAAAAAAAAAK" + "CDEFGHILMNQSTVWYACDEFR" + "GHILMNQSTVWY"


def _process(tmp_path, processor, lines, protein=PROTEIN):
    (tmp_path / "np.fasta").write_text(f">NP_1.1\n{protein}\n")
    (tmp_path / "in.txt").write_text("\n".join(lines) + "\n")
    outputs = [str(tmp_path / n) for n in ("o.fa", "r.tsv", "d.fa")]
    summary = processor(str(tmp_path / "in.txt"), str(tmp_path / "np.fasta"), *outputs)
    peptides = [line for line in Path(outputs[0]).read_text().splitlines() if not line.startswith(">")]
    return summary, peptides


class TestMissense:
    def test_lowercase_allele_becomes_one_residue(self, tmp_path):
        summary, peptides = _process(tmp_path, process_missense, ["NP_1.1:p.Glu14his"])
        assert summary["aceitas"] == 1
        assert peptides == ["CDHFGHILMNQSTVWYACDEFR"]

    def test_invalid_and_synonymous_alleles_are_rejected(self, tmp_path):
        summary, peptides = _process(tmp_path, process_missense, ["NP_1.1:p.Glu14Xyz", "NP_1.1:p.Glu14Glu"])
        assert summary["aceitas"] == 0 and peptides == []
        reasons = [r for _, r in summary["rejeitadas"]]
        assert "not a valid amino acid" in reasons[0]
        assert "synonymous" in reasons[1]

    def test_peptide_out_of_range_is_not_accepted(self, tmp_path):
        # Arg em 12 vira sitio novo e deixa o peptideo inicial com 12 aa; K em 11 corta antes: 1 aa
        summary, peptides = _process(tmp_path, process_missense, ["NP_1.1:p.Cys12Arg"])
        assert peptides == [] and summary["aceitas"] == 0
        assert "outside 7 to 35" in summary["rejeitadas"][0][1]


class TestIndel:
    def test_one_letter_and_lowercase_insertion_yield_peptide(self, tmp_path):
        summary, peptides = _process(tmp_path, process_indel,
                                     ["NP_1.1:p.Phe15_Gly16insG", "NP_1.1:p.Phe15_Gly16insgly"])
        assert summary["aceitas"] == 2
        assert peptides == ["CDEFGGHILMNQSTVWYACDEFR"] * 2

    def test_invalid_codes_and_positions_are_rejected(self, tmp_path):
        summary, peptides = _process(tmp_path, process_indel, [
            "NP_1.1:p.Phe15_His17insGly",   # posicoes nao vizinhas
            "NP_1.1:p.Ala15_Gly16insGly",   # WT da primeira ponta diverge
            "NP_1.1:p.Phe15_Ala16del",      # WT da segunda ponta diverge
            "NP_1.1:p.Xyz15del",            # WT invalido
            "NP_1.1:p.Phe15_Gly16insXyz",   # residuo inserido invalido
        ])
        assert summary["aceitas"] == 0 and peptides == []
        assert len(summary["rejeitadas"]) == 5

    def test_peptide_out_of_range_is_not_accepted(self, tmp_path):
        summary, peptides = _process(tmp_path, process_indel, ["NP_1.1:p.Ala10del"], protein="MK" + "A" * 40)
        assert peptides == [] and summary["aceitas"] == 0
        assert summary["rejeitadas"][0][1].startswith("no tryptic peptide")


class TestStoplossPosition:
    def test_repeated_peptide_position_comes_from_its_own_match(self, tmp_path):
        # Proteina MAAAAAAAQ K AAAAAAA + stop; c.52T>C troca TAA por CAA e o peptideo AAAAAAAQ repete o inicio
        rna = "ATG" + "GCT" * 7 + "CAA" + "AAA" + "GCT" * 7 + "TAA" + "TAA"
        (tmp_path / "nm.fasta").write_text(f">NM_9.1\n{rna}\n")
        (tmp_path / "cds.tsv").write_text("NM_9.1\tNP_9.1\t1\t54\n")
        (tmp_path / "in.txt").write_text("NM_9.1:c.52T>C\n")
        outputs = [str(tmp_path / n) for n in ("o.fa", "r.tsv")]
        summary = process_stoploss(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                   str(tmp_path / "cds.tsv"), *outputs)
        assert summary["aceitas"] == 1
        row = Path(outputs[1]).read_text().splitlines()[1].split("\t")
        assert row[4] == "AAAAAAAQ"
        assert row[3] == "11"


class TestInputLine:
    @pytest.mark.parametrize("line", [
        "rs123 NP_1.1:p.Glu14His", "NP_1.1:p.Glu14His rs123", "rs123\tNP_1.1:p.Glu14His", "rs123,NP_1.1:p.Glu14His",
    ])
    def test_rsid_separated_by_space_tab_or_comma(self, line):
        assert parse_hgvs_input_line(line) == ("NP_1.1", "p.Glu14His", "rs123")

    def test_rsid_with_space_reaches_relation_table(self, tmp_path):
        summary, peptides = _process(tmp_path, process_missense, ["rs123 NP_1.1:p.Glu14His"])
        assert summary["aceitas"] == 1 and peptides == ["CDHFGHILMNQSTVWYACDEFR"]
        assert "rs123" in (tmp_path / "r.tsv").read_text()
