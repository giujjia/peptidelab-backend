import re
from typing import Dict, Tuple, Optional

def strip_version(accession: str) -> str:
    return re.sub(r"\.\d+$", "", accession.strip())

def load_nm_cds_positions(path: str) -> Dict[str, Tuple[str, int, int]]:
    """Carrega posicoes CDS do TSV, retorna nm -> cds_start, cds_end 1-based"""
    result: Dict[str, Tuple[str, int, int]] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("NM\t"):
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            nm = strip_version(parts[0].strip())
            np = parts[1].strip()
            try:
                cds_start = int(parts[2])
                cds_end = int(parts[3])
            except ValueError:
                continue
            result[nm] = (np, cds_start, cds_end)
    return result

CODON_TABLE = {
    "TTT": "F", "TTC": "F", "TTA": "L", "TTG": "L", "CTT": "L", "CTC": "L", 
    "CTA": "L", "CTG": "L", "ATT": "I", "ATC": "I", "ATA": "I", "ATG": "M",
    "GTT": "V", "GTC": "V", "GTA": "V", "GTG": "V", "TCT": "S", "TCC": "S",
    "TCA": "S", "TCG": "S", "CCT": "P", "CCC": "P", "CCA": "P", "CCG": "P",
    "ACT": "T", "ACC": "T", "ACA": "T", "ACG": "T", "GCT": "A", "GCC": "A",
    "GCA": "A", "GCG": "A", "TAT": "Y", "TAC": "Y", "CAT": "H", "CAC": "H",
    "CAA": "Q", "CAG": "Q", "AAT": "N", "AAC": "N", "AAA": "K", "AAG": "K",
    "GAT": "D", "GAC": "D", "GAA": "E", "GAG": "E", "TGT": "C", "TGC": "C",
    "TGG": "W", "CGT": "R", "CGC": "R", "CGA": "R", "CGG": "R", "AGT": "S",
    "AGC": "S", "AGA": "R", "AGG": "R", "GGT": "G", "GGC": "G", "GGA": "G",
    "GGG": "G", "TAA": "STOP", "TAG": "STOP", "TGA": "STOP"
}

amino_hash = {
    "Ala": "a", "Arg": "r", "Asn": "n", "Asp": "d", "Cys": "c", "Gln": "q",
    "Glu": "e", "Gly": "g", "His": "h", "Ile": "i", "Leu": "l", "Lys": "k",
    "Met": "m", "Phe": "f", "Pro": "p", "Ser": "s", "Thr": "t", "Trp": "w",
    "Tyr": "y", "Val": "v", "Ter": "z"
}

def parse_hgvs_input_line(line: str) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """
    Parse uma linha de entrada extraindo (accession, hgvs_variant, rs_id).
    Suporta formatos como:
    - NP_000123.1:p.Arg175His
    - rs123\tNP_000123.1:p.Arg175His
    - NP_000123.1:p.Arg175His\trs123
    - NM_000123.3:c.123del\trs1234
    """
    line = line.strip().replace('\r', '')
    if not line:
        return None, None, None

    parts = [p.strip() for p in re.split(r'[\t,]+', line) if p.strip()]
    if not parts:
        return None, None, None

    acc_hgvs = None
    rs_id = "unk"

    for part in parts:
        if ":" in part and (part.startswith("NP_") or part.startswith("NM_") or part.startswith("XP_") or part.startswith("XM_") or part.startswith("ENSP") or part.startswith("ENST")):
            acc_hgvs = part
            break

    if not acc_hgvs:
        for part in parts:
            if ":" in part:
                acc_hgvs = part
                break

    for part in parts:
        if part != acc_hgvs and (part.startswith("rs") or part.isdigit()):
            rs_id = part if part.startswith("rs") else f"rs{part}"
            break

    if not acc_hgvs:
        return None, None, None

    acc, hgvs = acc_hgvs.split(":", 1)
    return acc.strip(), hgvs.strip(), rs_id
