import re
from typing import Dict, Tuple, Optional

def strip_version(accession: str) -> str:
    return re.sub(r"\.\d+$", "", accession.strip())


# Contrato do arquivo de relacao lido pela Analysis Tool: TSV com header, um peptideo por linha
# Position e a posicao inicial do peptideo na proteina, base 1
RELATION_HEADER = ("ProteinID", "SNP", "Mutation", "Position", "PeptideSequence", "ReferencePeptide")


def _campo(valor) -> str:
    return re.sub(r"[\t\r\n]+", " ", str(valor if valor is not None else "")).strip()


def write_relation_header(f) -> None:
    f.write("\t".join(RELATION_HEADER) + "\n")


def write_relation_row(f, protein_id, snp, mutation, position_1based: int, peptide: str, reference: str) -> None:
    valores = (protein_id, snp, mutation, int(position_1based), peptide.upper(), reference.upper())
    f.write("\t".join(_campo(v) for v in valores) + "\n")


def codigo_aminoacido(aa: str):
    """Codigo de uma letra maiusculo para 'A', 'Ala' ou 'ALA'; Ter vira Z; None se desconhecido"""
    if not aa:
        return None
    if len(aa) == 1:
        return aa.upper() if aa.isalpha() or aa == "*" else None
    codigo = amino_hash.get(aa.capitalize())
    return codigo.upper() if codigo else None


def write_fasta(f, header: str, sequence: str) -> None:
    f.write(f">{_campo(header)}\n{sequence.upper()}\n")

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


def accession_version(accession: str) -> Optional[int]:
    """Numero da versao do accession ('NM_1.2' -> 2) ou None se nao informado"""
    m = re.search(r"\.(\d+)$", accession.strip())
    return int(m.group(1)) if m else None


def load_transcripts_versioned(path: str) -> Dict[str, Dict[Optional[int], str]]:
    """Carrega FASTA de transcritos separando cada versao: base -> {versao: sequencia}"""
    result: Dict[str, Dict[Optional[int], str]] = {}
    atual = None
    with open(path, "r") as f:
        for line in f:
            line = line.strip().replace("\r", "")
            if not line:
                continue
            if line.startswith(">"):
                header = line[1:].split()
                atual = None
                if header:
                    base = strip_version(header[0])
                    versao = accession_version(header[0])
                    result.setdefault(base, {})[versao] = ""
                    atual = (base, versao)
            elif atual is not None:
                result[atual[0]][atual[1]] += line
    return result


def load_nm_cds_versioned(path: str) -> Dict[str, Dict[Optional[int], Tuple[str, int, int]]]:
    """Carrega posicoes CDS por versao: base -> {versao: (np, cds_start, cds_end)}"""
    result: Dict[str, Dict[Optional[int], Tuple[str, int, int]]] = {}
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("NM\t"):
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            try:
                cds_start = int(parts[2])
                cds_end = int(parts[3])
            except ValueError:
                continue
            acc = parts[0].strip()
            result.setdefault(strip_version(acc), {})[accession_version(acc)] = (parts[1].strip(), cds_start, cds_end)
    return result


def resolve_transcript(accession: str, transcritos: dict, cds: dict) -> Optional[dict]:
    """Escolhe uma unica versao do transcrito com CDS correspondente

    Usa a versao pedida; se ausente, a mais recente disponivel do mesmo transcrito.
    CDS sem versao no arquivo vale para qualquer versao da sequencia
    """
    base = strip_version(accession)
    pedida = accession_version(accession)
    versoes_seq = transcritos.get(base, {})
    versoes_cds = cds.get(base, {})

    def cds_da(versao):
        return versoes_cds.get(versao, versoes_cds.get(None))

    candidatas = [v for v in versoes_seq if cds_da(v) is not None]
    if not candidatas:
        return None
    usada = pedida if pedida in candidatas else max(candidatas, key=lambda v: -1 if v is None else v)
    return {
        "sequencia": versoes_seq[usada],
        "cds": cds_da(usada),
        "pedida": pedida,
        "usada": usada,
        "substituida": pedida is not None and pedida != usada,
    }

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
