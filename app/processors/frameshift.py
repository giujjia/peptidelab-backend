import re
import logging
from app.processors.utils import (
    MOTIVO_FORMATO, linha_ignoravel,
    collect_hgvs_bases, parse_hgvs_input_line, translate_orf, write_fasta,
    load_transcripts_versioned, load_nm_cds_versioned, resolve_transcript
)

logger = logging.getLogger(__name__)

# Bases removidas opcionais: c.2_3delinsAA e a forma padrao HGVS
RE_DELINS    = re.compile(r"^c\.(\d+)(?:_(\d+))?del([ACGTN]*)ins([ACGTN]+)$", re.IGNORECASE)
RE_INS       = re.compile(r"^c\.(\d+)_(\d+)ins([ACGTN]+)$", re.IGNORECASE)
RE_DEL_RANGE = re.compile(r"^c\.(\d+)_(\d+)del([ACGTN]+)?$", re.IGNORECASE)
RE_DEL_SINGLE = re.compile(r"^c\.(\d+)del([ACGTN]+)?$", re.IGNORECASE)
RE_DUP_RANGE  = re.compile(r"^c\.(\d+)_(\d+)dup([ACGTN]+)?$", re.IGNORECASE)
RE_DUP_SINGLE = re.compile(r"^c\.(\d+)dup([ACGTN]+)?$", re.IGNORECASE)
RE_SUB       = re.compile(r"^c\.(\d+)([ACGTN])>([ACGTN])$", re.IGNORECASE)


def _parse_hgvs(hgvs: str):
    """Interpreta HGVS cDNA preservando tipo e limites: (tipo, pos1, pos2, bases_ref, bases_novas) ou None

    Bases de referencia vazias significam nao declaradas
    """
    m = RE_DELINS.match(hgvs)
    if m:
        pos1 = int(m.group(1))
        pos2 = int(m.group(2)) if m.group(2) else pos1
        return "delins", pos1, pos2, m.group(3).upper(), m.group(4).upper()
    m = RE_DUP_RANGE.match(hgvs)
    if m:
        return "dup", int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper(), ""
    m = RE_DUP_SINGLE.match(hgvs)
    if m:
        pos = int(m.group(1))
        return "dup", pos, pos, (m.group(2) or "").upper(), ""
    m = RE_INS.match(hgvs)
    if m:
        return "ins", int(m.group(1)), int(m.group(2)), "", m.group(3).upper()
    m = RE_DEL_RANGE.match(hgvs)
    if m:
        return "del", int(m.group(1)), int(m.group(2)), (m.group(3) or "").upper(), ""
    m = RE_DEL_SINGLE.match(hgvs)
    if m:
        pos = int(m.group(1))
        return "del", pos, pos, (m.group(2) or "").upper(), ""
    m = RE_SUB.match(hgvs)
    if m:
        pos = int(m.group(1))
        return "sub", pos, pos, m.group(2).upper(), m.group(3).upper()
    return None


def aplicar_hgvs_cdna(nucleotides: str, orf: int, hgvs: str, cds_len: int = None):
    """Aplica variante cDNA (posicoes base 1 relativas ao inicio do CDS em orf)

    Retorna (sequencia_mutada, bases_removidas, bases_inseridas) ou None quando a
    variante nao e interpretavel, sai do transcrito ou declara bases diferentes da referencia
    """
    parsed = _parse_hgvs(hgvs)
    if parsed is None:
        return None
    tipo, pos1, pos2, ref, novas = parsed
    if pos1 < 1 or pos2 < pos1:
        return None
    if cds_len is not None and pos2 > cds_len:
        return None
    if tipo == "ins" and pos2 != pos1 + 1:
        return None

    inicio = orf + pos1 - 1
    fim = orf + pos2
    if fim > len(nucleotides):
        return None
    trecho = nucleotides[inicio:fim].upper()
    if ref and tipo != "ins" and ref != trecho:
        return None

    if tipo == "ins":
        # Insercao entre pos1 e pos2
        return nucleotides[:inicio + 1] + novas + nucleotides[inicio + 1:], 0, len(novas)
    if tipo == "dup":
        # Copia das bases reais inserida logo apos o ultimo nucleotideo duplicado
        return nucleotides[:fim] + trecho + nucleotides[fim:], 0, len(trecho)
    if tipo == "del":
        return nucleotides[:inicio] + nucleotides[fim:], len(trecho), 0
    return nucleotides[:inicio] + novas + nucleotides[fim:], len(trecho), len(novas)


def process_frameshift(
    input_file: str,
    ref_fasta_nm: str,
    nm_cds_path: str,
    output_fasta: str,
    output_inframe: str,
    output_ext: str,
):
    """
    Processa mutacoes Frameshift usando transcritos NM.
    Gera 3 saidas: frameshift puro, inframe e extensao C-terminal.
    Retorna resumo com linhas aceitas, rejeitadas e substituicoes de versao NM
    """
    target_bases = collect_hgvs_bases(input_file)
    nm_cds = load_nm_cds_versioned(nm_cds_path, target_bases=target_bases)
    transcritos = load_transcripts_versioned(ref_fasta_nm, target_bases=target_bases)
    resumo = {"aceitas": 0, "rejeitadas": [], "substituicoes": []}

    with open(input_file, "r") as src, \
         open(output_fasta, "w") as dst, \
         open(output_inframe, "w") as inframe_f, \
         open(output_ext, "w") as ext_f:

        for raw in src:
            acc, hgvs, rs_id = parse_hgvs_input_line(raw)
            if not acc or not hgvs:
                if not linha_ignoravel(raw):
                    resumo["rejeitadas"].append((raw.strip(), MOTIVO_FORMATO))
                continue
            linha = raw.strip()

            escolha = resolve_transcript(acc, transcritos, nm_cds)
            if escolha is None:
                resumo["rejeitadas"].append((linha, f"transcript {acc} has no sequence or CDS in reference"))
                continue
            if escolha["substituida"]:
                resumo["substituicoes"].append(
                    (linha, f"{acc} not found in reference; used version {acc.split('.')[0]}.{escolha['usada']}")
                )

            np_id, cds_start, cds_end = escolha["cds"]
            nucleotides = escolha["sequencia"]
            if cds_start < 1 or cds_end < cds_start or cds_end > len(nucleotides):
                resumo["rejeitadas"].append((linha, f"CDS {cds_start}-{cds_end} out of transcript bounds ({len(nucleotides)} nt)"))
                continue
            orf = cds_start - 1
            cds_len = cds_end - cds_start + 1
            ref_protein_len = (cds_end - cds_start) // 3

            aplicada = aplicar_hgvs_cdna(nucleotides, orf, hgvs, cds_len=cds_len)
            if aplicada is None:
                resumo["rejeitadas"].append((linha, "invalid variant, out of CDS bounds, or declared bases do not match reference"))
                continue
            sequence, removidas, inseridas = aplicada
            is_inframe = (inseridas - removidas) % 3 == 0

            protein = translate_orf(sequence, orf)
            if not protein:
                resumo["rejeitadas"].append((linha, "variant produces empty protein sequence"))
                continue
            if is_inframe:
                ref_protein = translate_orf(nucleotides, orf)
                if protein == ref_protein:
                    resumo["rejeitadas"].append((linha, "variant does not change the translated protein"))
                    continue
            resumo["aceitas"] += 1

            is_ext = (not is_inframe) and (len(protein) > ref_protein_len)

            if is_inframe:
                dest = inframe_f
            elif is_ext:
                dest = ext_f
            else:
                dest = dst

            write_fasta(dest, f"{np_id}|{rs_id}", protein)

    for linha, nota in resumo["substituicoes"]:
        logger.warning(f"Frameshift: {nota} ({linha})")
    if resumo["rejeitadas"]:
        logger.warning(
            f"Frameshift: {len(resumo['rejeitadas'])} linha(s) rejeitada(s), {resumo['aceitas']} aceita(s): "
            + "; ".join(f"{linha} ({motivo})" for linha, motivo in resumo["rejeitadas"][:20])
        )
    return resumo
