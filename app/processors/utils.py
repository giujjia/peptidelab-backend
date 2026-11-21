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


# Motivo padrao para linha que nao segue a sintaxe aceita pelo processador
MOTIVO_FORMATO = "line does not match expected format"
# Linha valida que nao gerou peptideo dentro da faixa detectavel
REASON_NO_PEPTIDE = "no tryptic peptide of 7 to 35 aa contains the variant"

# Residuos padrao em uma letra; Z marca o codon de parada neste projeto
STANDARD_AMINO_ACIDS = set("ACDEFGHIKLMNPQRSTVWY")


def hgvs_residues(text: str) -> Optional[str]:
    """Residuos em uma letra maiuscula para 'Gly', 'GlyAla', 'gly', 'G', 'GA', 'Ter' ou '*'; None se invalido

    Tres letras tem precedencia, como recomenda o HGVS; parada vira Z
    """
    text = (text or "").strip()
    if not text:
        return None
    if len(text) % 3 == 0:
        triplets = [text[i:i + 3].capitalize() for i in range(0, len(text), 3)]
        if all(t in amino_hash for t in triplets):
            return "".join(amino_hash[t] for t in triplets).upper()
    letters = text.upper().replace("*", "Z")
    if all(c in STANDARD_AMINO_ACIDS or c == "Z" for c in letters):
        return letters
    return None


def linha_ignoravel(lin: str) -> bool:
    """Linha vazia ou comentario nao conta como aceita nem rejeitada"""
    texto = lin.strip()
    return not texto or texto.startswith("#")


def write_fasta(f, header: str, sequence: str) -> None:
    f.write(f">{_campo(header)}\n{sequence.upper()}\n")


def write_dbf_groups(f, dbf_groups: Dict[str, list]) -> None:
    """Escreve _dbf.fasta por proteina separando peptideos adicionais sem R/K terminal"""
    for prot_id, peps in dbf_groups.items():
        if not peps:
            continue
        tryptic_end = [p for p in peps if p[-1].upper() in ("R", "K")]
        non_tryptic_end = [p for p in peps if p[-1].upper() not in ("R", "K")]
        if not non_tryptic_end:
            write_fasta(f, prot_id, "".join(tryptic_end))
        else:
            # Primeiro peptideo sem R/K fecha o bloco principal; demais ganham entrada propria
            write_fasta(f, prot_id, "".join(tryptic_end) + non_tryptic_end[0])
            for extra in non_tryptic_end[1:]:
                write_fasta(f, prot_id, extra)

def accession_version(accession: str) -> Optional[int]:
    """Numero da versao do accession ('NM_1.2' -> 2) ou None se nao informado"""
    m = re.search(r"\.(\d+)$", accession.strip())
    return int(m.group(1)) if m else None


def collect_hgvs_bases(input_file: str) -> set:
    bases = set()
    with open(input_file, "r") as f:
        for raw in f:
            acc, hgvs, _ = parse_hgvs_input_line(raw)
            if acc and hgvs:
                bases.add(strip_version(acc))
    return bases


def load_proteins_fasta(path: str, target_bases: Optional[set] = None) -> Dict[str, str]:
    result: Dict[str, str] = {}
    current = None
    chunks = []
    with open(path, "r") as f:
        if target_bases is not None and not target_bases:
            return result
        for lin in f:
            lin = lin.strip().replace("\r", "")
            if not lin:
                continue
            if lin.startswith(">"):
                if current is not None:
                    result[current] = "".join(chunks)
                head = lin.split("|")
                if len(head) > 3:
                    idnp = head[3].split(".")[0]
                else:
                    parts = lin.split()
                    idnp = parts[0][1:].split(".")[0] if parts else ""
                if target_bases is not None and idnp not in target_bases:
                    current = None
                    chunks = []
                else:
                    current = idnp
                    chunks = []
            elif current is not None:
                chunks.append(lin)
    if current is not None:
        result[current] = "".join(chunks)
    return result


def load_transcripts_versioned(path: str, target_bases: Optional[set] = None) -> Dict[str, Dict[Optional[int], str]]:
    """Carrega FASTA de transcritos separando cada versao: base -> {versao: sequencia}"""
    result: Dict[str, Dict[Optional[int], str]] = {}
    atual = None
    chunks = []
    with open(path, "r") as f:
        if target_bases is not None and not target_bases:
            return result
        for line in f:
            line = line.strip().replace("\r", "")
            if not line:
                continue
            if line.startswith(">"):
                if atual is not None:
                    result.setdefault(atual[0], {})[atual[1]] = "".join(chunks)
                header = line[1:].split()
                atual = None
                chunks = []
                if header:
                    base = strip_version(header[0])
                    if target_bases is None or base in target_bases:
                        versao = accession_version(header[0])
                        atual = (base, versao)
            elif atual is not None:
                chunks.append(line)
    if atual is not None:
        result.setdefault(atual[0], {})[atual[1]] = "".join(chunks)
    return result


def load_nm_cds_versioned(path: str, target_bases: Optional[set] = None) -> Dict[str, Dict[Optional[int], Tuple[str, int, int]]]:
    """Carrega posicoes CDS por versao: base -> {versao: (np, cds_start, cds_end)}"""
    result: Dict[str, Dict[Optional[int], Tuple[str, int, int]]] = {}
    with open(path, "r", encoding="utf-8") as fh:
        if target_bases is not None and not target_bases:
            return result
        for line in fh:
            line = line.strip()
            if not line or line.startswith("NM\t"):
                continue
            parts = line.split("\t")
            if len(parts) < 4:
                continue
            acc = parts[0].strip()
            base = strip_version(acc)
            if target_bases is not None and base not in target_bases:
                continue
            try:
                cds_start = int(parts[2])
                cds_end = int(parts[3])
            except ValueError:
                continue
            result.setdefault(base, {})[accession_version(acc)] = (parts[1].strip(), cds_start, cds_end)
    return result


def digest_tryptic(sequence: str, case_sensitive: bool = False) -> list:
    """In silico Trypsin/P digestion returning (peptide, start_0based) tuples"""
    peptides = []
    start = 0
    length = len(sequence)
    cleavage = ("R", "K") if case_sensitive else ("R", "K", "r", "k")
    for i in range(length):
        if sequence[i] in cleavage:
            peptides.append((sequence[start:i + 1], start))
            start = i + 1
    if start < length:
        peptides.append((sequence[start:], start))
    return peptides


def translate_orf(nucleotides: str, orf: int) -> str:
    protein = []
    for i in range(orf, len(nucleotides) - 2, 3):
        codon = nucleotides[i:i + 3].upper()
        aa = CODON_TABLE.get(codon)
        if aa == "STOP":
            break
        protein.append(aa if aa else "X")
    return "".join(protein)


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

    # rsID pode vir antes ou depois do HGVS separado por tabulacao, virgula ou espaco
    parts = [p.strip() for p in re.split(r'[\s,]+', line) if p.strip()]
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
