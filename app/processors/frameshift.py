import re
from app.processors.utils import load_nm_cds_positions, strip_version, CODON_TABLE, parse_hgvs_input_line

RE_DELINS    = re.compile(r"^c\.(\d+)_(\d+)del([ACGTN]+)ins([ACGTN]+)$", re.IGNORECASE)
RE_INS       = re.compile(r"^c\.(\d+)_(\d+)ins([ACGTN]+)$", re.IGNORECASE)
RE_DEL_RANGE = re.compile(r"^c\.(\d+)_(\d+)del([ACGTN]+)?$", re.IGNORECASE)
RE_DEL_SINGLE = re.compile(r"^c\.(\d+)del([ACGTN]+)?$", re.IGNORECASE)
RE_DUP_RANGE  = re.compile(r"^c\.(\d+)_(\d+)dup([ACGTN]+)?$", re.IGNORECASE)
RE_DUP_SINGLE = re.compile(r"^c\.(\d+)dup([ACGTN]+)?$", re.IGNORECASE)
RE_SUB       = re.compile(r"^c\.(\d+)([ACGTN])>([ACGTN])$", re.IGNORECASE)

def _parse_hgvs(hgvs: str):
    """Interpreta HGVS de indel, retorna cds_pos, del_len, ins_seq ou None"""
    m = RE_DELINS.match(hgvs)
    if m:
        return int(m.group(1)), len(m.group(3).upper()), m.group(4).upper()

    m = RE_DUP_RANGE.match(hgvs)
    if m:
        seq = (m.group(3) or "").upper()
        pos1 = int(m.group(1))
        pos2 = int(m.group(2))
        dup_seq = seq if seq else "A" * (abs(pos2 - pos1) + 1)
        return pos2, 0, dup_seq

    m = RE_DUP_SINGLE.match(hgvs)
    if m:
        seq = (m.group(2) or "A").upper()
        return int(m.group(1)), 0, seq

    m = RE_INS.match(hgvs)
    if m:
        return int(m.group(1)), 0, m.group(3).upper()

    m = RE_DEL_RANGE.match(hgvs)
    if m:
        pos1 = int(m.group(1))
        pos2 = int(m.group(2))
        del_seq = (m.group(3) or "").upper()
        del_len = len(del_seq) if del_seq else abs(pos2 - pos1) + 1
        return pos1, del_len, ""

    m = RE_DEL_SINGLE.match(hgvs)
    if m:
        del_seq = (m.group(2) or "").upper()
        return int(m.group(1)), len(del_seq) if del_seq else 1, ""

    m = RE_SUB.match(hgvs)
    if m:
        return int(m.group(1)), 1, m.group(3).upper()

    return None


def _apply_indel(nucleotides: str, orf: int, cds_pos: int, del_len: int, ins_seq: str) -> str:
    """Aplica indel no transcript, cds_pos 1-based relativo ao CDS"""
    abs_pos = orf + cds_pos - 1
    seqs = list(nucleotides)
    seqs[abs_pos:abs_pos + del_len] = list(ins_seq)
    return "".join(seqs)


def _translate(nucleotides: str, orf: int) -> str:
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
    """
    nm_cds = load_nm_cds_positions(nm_cds_path)

    # carrega transcritos NM do FASTA
    transcritos: dict = {}
    current_nm = None
    with open(ref_fasta_nm, "r") as f:
        for line in f:
            line = line.strip().replace("\r", "")
            if not line:
                continue
            if line.startswith(">"):
                header = line[1:].split()
                if header:
                    current_nm = strip_version(header[0])
                    transcritos.setdefault(current_nm, "")
            elif current_nm is not None:
                transcritos[current_nm] += line

    with open(input_file, "r") as src, \
         open(output_fasta, "w") as dst, \
         open(output_inframe, "w") as inframe_f, \
         open(output_ext, "w") as ext_f:

        for raw in src:
            acc, hgvs, rs_id = parse_hgvs_input_line(raw)
            if not acc or not hgvs:
                continue

            nm_id = strip_version(acc)
            parsed = _parse_hgvs(hgvs)
            if parsed is None:
                continue

            cds_pos, del_len, ins_seq = parsed
            is_inframe = (len(ins_seq) - del_len) % 3 == 0

            if nm_id not in transcritos or nm_id not in nm_cds:
                continue

            np_id, cds_start, cds_end = nm_cds[nm_id]
            orf = cds_start - 1
            ref_protein_len = (cds_end - cds_start) // 3

            if orf <= 0:
                continue

            sequence = _apply_indel(transcritos[nm_id], orf, cds_pos, del_len, ins_seq)
            if not sequence:
                continue

            protein = _translate(sequence, orf)

            is_ext = (not is_inframe) and (len(protein) > ref_protein_len)

            if is_inframe:
                dest = inframe_f
            elif is_ext:
                dest = ext_f
            else:
                dest = dst

            dest.write(f">{np_id}|{rs_id}\n")
            dest.write(protein + "\n")
