import re
import logging
from app.processors.utils import (
    MOTIVO_FORMATO, linha_ignoravel,
    CODON_TABLE, parse_hgvs_input_line, write_fasta, write_relation_header, write_relation_row,
    load_transcripts_versioned, load_nm_cds_versioned, resolve_transcript
)

logger = logging.getLogger(__name__)

STOP_CODONS = {"TAA", "TAG", "TGA"}
RE_CDS_SNP = re.compile(r"^c\.(\d+)([ACGT])>([ACGT])$", re.IGNORECASE)

def _parse_snp_hgvs(hgvs: str):
    """Retorna cds_pos, ref, alt ou None"""
    m = RE_CDS_SNP.match(hgvs)
    if not m:
        return None
    return int(m.group(1)), m.group(2).upper(), m.group(3).upper()

def _apply_snp(nucleotides: str, abs_pos: int, ref: str, alt: str):
    """Aplica SNP em abs_pos 0-based, retorna sequencia mutada ou None se base nao bate"""
    if abs_pos >= len(nucleotides):
        return None
    if nucleotides[abs_pos].upper() != ref:
        return None
    return nucleotides[:abs_pos] + alt + nucleotides[abs_pos + 1:]

def _translate_readthrough(nucleotides: str, orf: int, stop_pos: int, new_aa: str) -> str:
    """Traduz substituindo o stop original pelo novo aa e continua ate o proximo stop"""
    protein = ""
    for i in range(orf, len(nucleotides) - 2, 3):
        aa_pos = (i - orf) // 3 + 1
        codon = nucleotides[i:i + 3].upper()
        if codon not in CODON_TABLE:
            break
        aa = CODON_TABLE[codon]
        if aa == "STOP":
            if aa_pos == stop_pos:
                protein += new_aa
            else:
                break
        else:
            protein += aa
    return protein

def _translate_reference(nucleotides: str, orf: int) -> str:
    """Traduz do orf ate o primeiro stop"""
    protein = ""
    for i in range(orf, len(nucleotides) - 2, 3):
        codon = nucleotides[i:i + 3].upper()
        if codon in CODON_TABLE:
            if CODON_TABLE[codon] == "STOP":
                break
            protein += CODON_TABLE[codon]
        else:
            break
    return protein

def _find_tryptic(protein: str, stop_pos: int):
    """Encontra ultimo R/K antes do stop e retorna sitio, peptideo triptico e posicao"""
    site_pos = None
    limit = min(stop_pos - 1, len(protein))
    for i in range(limit):
        if protein[i] in ("R", "K"):
            site_pos = i

    if site_pos is None:
        return None, None, None

    seq_sub = protein[site_pos:]
    m = re.search(r"([^RK]+(R|K|$))", seq_sub)
    if not m:
        return None, None, None

    pep = m.group(1)
    if not (7 <= len(pep) <= 35):
        return None, None, None

    return site_pos, pep, protein.find(pep)

def process_stoploss(
    input_file: str,
    ref_fasta_nm: str,
    nm_cds_path: str,
    output_fasta: str,
    output_relacao: str,
):
    """
    Processa mutacoes Stop-Loss usando transcritos NM.
    Gera 2 saidas: dbsaida (peptideo mutado) e relacao (dbpepmutref).
    """
    nm_cds = load_nm_cds_versioned(nm_cds_path)
    transcritos = load_transcripts_versioned(ref_fasta_nm)
    resumo = {"aceitas": 0, "rejeitadas": [], "substituicoes": []}

    with open(input_file, "r") as src, \
         open(output_fasta, "w") as out_f, \
         open(output_relacao, "w") as rel_f:

        write_relation_header(rel_f)
        for raw in src:
            acc, hgvs, rs_id = parse_hgvs_input_line(raw)
            if not acc or not hgvs:
                if not linha_ignoravel(raw):
                    resumo["rejeitadas"].append((raw.strip(), MOTIVO_FORMATO))
                continue

            linha = raw.strip()
            parsed = _parse_snp_hgvs(hgvs)
            if parsed is None:
                resumo["rejeitadas"].append((linha, "variante fora do formato c.<pos><ref>><alt>"))
                continue
            cds_pos, ref, alt = parsed

            escolha = resolve_transcript(acc, transcritos, nm_cds)
            if escolha is None:
                resumo["rejeitadas"].append((linha, f"transcrito {acc} sem sequencia ou CDS na referencia"))
                continue
            if escolha["substituida"]:
                resumo["substituicoes"].append(
                    (linha, f"{acc} ausente na referencia; usada a versao {acc.split('.')[0]}.{escolha['usada']}")
                )

            np_id, cds_start, cds_end = escolha["cds"]
            nucleotides = escolha["sequencia"]
            if cds_pos < 1 or cds_start < 1 or cds_end > len(nucleotides):
                resumo["rejeitadas"].append((linha, "posicao ou CDS fora do transcrito"))
                continue
            orf = cds_start - 1
            abs_pos = cds_start + cds_pos - 2

            # Linha so conta como aceita depois de gerar o peptideo
            mutated = _apply_snp(nucleotides, abs_pos, ref, alt)
            if mutated is None:
                resumo["rejeitadas"].append((linha, "base declarada diverge da referencia"))
                continue

            # verifica se o stop codon foi realmente destruido
            stop_codon = mutated[cds_end - 3:cds_end].upper()
            new_aa = CODON_TABLE.get(stop_codon, "X")
            if stop_codon in STOP_CODONS or new_aa == "STOP":
                resumo["rejeitadas"].append((linha, "variante nao remove o codon de parada"))
                continue

            stop_pos = (cds_end - cds_start + 1) // 3
            protein = _translate_readthrough(mutated, orf, stop_pos, new_aa)
            if not protein:
                resumo["rejeitadas"].append((linha, "sem extensao traduzida apos o codon de parada"))
                continue

            site_pos, pep, pep_abs = _find_tryptic(protein, stop_pos)
            if pep is None:
                resumo["rejeitadas"].append((linha, "sem peptideo triptico na extensao"))
                continue
            resumo["aceitas"] += 1

            ref_protein = _translate_reference(nucleotides, orf)
            ref_sub = ref_protein[site_pos:site_pos + (stop_pos - site_pos) - 1]
            m = re.search(r"([^RK]+(R|K|$))", ref_sub)
            pep_ref = m.group(1) if m else ref_sub

            write_fasta(out_f, np_id, pep)
            write_relation_row(rel_f, np_id, rs_id, hgvs, pep_abs + 1, pep, pep_ref)

    for linha, nota in resumo["substituicoes"]:
        logger.warning(f"Stoploss: {nota} ({linha})")
    if resumo["rejeitadas"]:
        logger.warning(f"Stoploss: {len(resumo['rejeitadas'])} linha(s) rejeitada(s), {resumo['aceitas']} aceita(s)")
    return resumo
