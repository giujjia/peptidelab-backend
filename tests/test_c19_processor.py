"""Resumo do Processor com linhas fora do formato e stoploss sem saida (N05)"""
import os
import sys
from pathlib import Path


sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.missense import process_missense  # noqa: E402
from app.processors.stoploss import process_stoploss  # noqa: E402


class TestResumoDoProcessor:
    def test_linha_fora_do_formato_entra_nas_rejeitadas(self, tmp_path):
        # Proteina sem R ou K: o peptideo e a proteina inteira, dentro de 7 a 35 aa
        (tmp_path / "np.fasta").write_text(">NP_1.1\nMEEPQSDPSVEPPLSQETF\n")
        (tmp_path / "in.txt").write_text("# comentario\n\nNP_1.1:p.Glu2Ala\nisto nao e hgvs\n")
        saidas = [str(tmp_path / n) for n in ("o.fa", "r.tsv", "d.fa")]
        resumo = process_missense(str(tmp_path / "in.txt"), str(tmp_path / "np.fasta"), *saidas)
        assert resumo["aceitas"] == 1
        assert [linha for linha, _ in resumo["rejeitadas"]] == ["isto nao e hgvs"]

    def test_stoploss_sem_peptideo_nao_conta_como_aceita(self, tmp_path):
        # CDS ATG AAA TAA; c.7T>C troca o stop por CAA e a extensao termina sem sitio triptico
        (tmp_path / "nm.fasta").write_text(">NM_1.1\nATGAAATAAGGG\n")
        (tmp_path / "cds.tsv").write_text("NM_1.1\tNP_1.1\t1\t9\n")
        (tmp_path / "in.txt").write_text("NM_1.1:c.7T>C\nNM_1.1:c.7G>C\nNM_1.1:c.8A>G\n")
        saidas = [str(tmp_path / n) for n in ("o.fa", "r.tsv")]
        resumo = process_stoploss(str(tmp_path / "in.txt"), str(tmp_path / "nm.fasta"),
                                  str(tmp_path / "cds.tsv"), *saidas)
        gerados = Path(saidas[0]).read_text().count(">")
        assert resumo["aceitas"] == gerados
        assert resumo["aceitas"] + len(resumo["rejeitadas"]) == 3
        motivos = dict(resumo["rejeitadas"])
        assert motivos["NM_1.1:c.7G>C"] == "declared base does not match reference"
        assert motivos["NM_1.1:c.8A>G"] == "variant does not remove the stop codon"
