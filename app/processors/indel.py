import re
import logging
from app.processors.utils import (
    MOTIVO_FORMATO, REASON_NO_PEPTIDE, linha_ignoravel, hgvs_residues,
    codigo_aminoacido, digest_tryptic, load_proteins_fasta, parse_hgvs_input_line,
    write_fasta, write_relation_header, write_relation_row
)

logger = logging.getLogger(__name__)

RE_INDEL_DEL_SINGLE = re.compile(r"^p\.([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_DEL_RANGE  = re.compile(r"^p\.([a-zA-Z]+)(\d+)_([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_INS        = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?ins([a-zA-Z\*]+)$", re.IGNORECASE)
RE_INDEL_DELINS     = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?delins([a-zA-Z\*]+)$", re.IGNORECASE)

def _inserted_residues(text: str):
    """Residuos inseridos em minusculas (marcam a regiao alterada) ou None se algum codigo for invalido"""
    residues = hgvs_residues(text)
    return list(residues.lower()) if residues else None


def _parse_indel_line(lin: str):
    """(np, snp, ref, pos1, var, alt, indel, tipo, inseridos, ref2) ou None

    inseridos None indica codigo de aminoacido invalido; ref2 e o residuo informado na segunda posicao
    """
    lin = lin.strip().replace("\r", "")
    if not lin:
        return None

    acc, hgvs, rs_id = parse_hgvs_input_line(lin)
    if acc and hgvs:
        np = acc.split(".")[0]

        m = RE_INDEL_DEL_SINGLE.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            return np, rs_id, ref, pos1, "del", None, None, None, [], None

        m = RE_INDEL_DEL_RANGE.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            pos2 = int(m.group(4))
            return np, rs_id, ref, pos1, pos2, None, "del", None, [], m.group(3)

        # delins antes de ins: o padrao de insercao tambem casaria "delins"
        m = RE_INDEL_DELINS.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            pos2 = int(m.group(4)) if m.group(4) else pos1
            return np, rs_id, ref, pos1, pos2, None, "delins", None, _inserted_residues(m.group(5)), m.group(3) or None

        m = RE_INDEL_INS.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            pos2 = int(m.group(4)) if m.group(4) else pos1 + 1
            return np, rs_id, ref, pos1, pos2, None, "ins", None, _inserted_residues(m.group(5)), m.group(3) or None

    linhas = lin.split("\t")
    if len(linhas) >= 5:
        np = linhas[0].split(".")[0]
        snp_id = linhas[1]
        ref = linhas[2]
        try:
            pos1 = int(linhas[3])
        except ValueError:
            return None

        var_raw = linhas[4]
        if var_raw == "del":
            var = "del"
        elif var_raw.isdigit():
            var = int(var_raw)
        else:
            return None

        alt = linhas[5] if len(linhas) > 5 else None
        indel = linhas[6] if len(linhas) > 6 else None
        tipo = linhas[7] if len(linhas) > 7 else None
        # Formato tabular antigo: cada coluna extra e um residuo inserido
        extra_aas = []
        for item in (linhas[6:] if len(linhas) > 6 else []):
            converted = _inserted_residues(item)
            if converted is None:
                extra_aas = None
                break
            extra_aas += converted

        return np, snp_id, ref, pos1, var, alt, indel, tipo, extra_aas, None

    return None

def _stop_codon(peptideo: str):
    """Trunca peptideo no stop (z) mantendo apenas a porcao anterior"""
    pos = peptideo.find("z")
    if pos == -1:
        return peptideo
    return peptideo[:pos]

def _sitio_triptico(peptideo: str) -> list:
    """Retorna lista de (subpeptideo, offset_0based) tripticos validos de 7 a 35 aa"""
    return [
        (pep, offset)
        for pep, offset in digest_tryptic(peptideo, case_sensitive=False)
        if 7 <= len(pep) <= 35
    ]

def _reference_peptide(sequence: str, pos1: int) -> str:
    for ref_pep, start in digest_tryptic(sequence.upper()):
        if start <= pos1 - 1 < start + len(ref_pep):
            return ref_pep
    return ""


def _emit_mutated_peptides(aminoacidos: str, np: str, snp_id: str, mutacao: str, ref_pep_fn, dbsaida, dbrelacao):
    generated = 0
    pieces = []
    for pep, block_start in digest_tryptic(aminoacidos, case_sensitive=True):
        if not re.search(r"[a-z]", pep):
            continue
        pepref = ref_pep_fn(pep)
        if "z" in pep:
            pep = _stop_codon(pep)
            if not pep:
                continue
        if re.search(r"[rk]", pep):
            sub_peptides = _sitio_triptico(pep)
        elif 7 <= len(pep) <= 35:
            sub_peptides = [(pep, 0)]
        else:
            sub_peptides = []
        for sub_pep, sub_offset in sub_peptides:
            write_fasta(dbsaida, np, sub_pep)
            generated += 1
            write_relation_row(dbrelacao, np, snp_id, mutacao, block_start + sub_offset + 1, sub_pep, pepref)
            pieces.append(sub_pep)
    return generated, pieces


def process_indel(
    input_file: str,
    ref_fasta: str,
    output_fasta: str,
    output_tsv: str,
    output_dbfinal: str,
):
    """Processa mutacoes Indel usando referencia NP

    Retorna resumo com quantidade de linhas aceitas e rejeitadas com motivo
    """
    target_bases = set()
    with open(input_file, "r") as f:
        for lin in f:
            parsed = _parse_indel_line(lin)
            if parsed:
                target_bases.add(parsed[0])
    hash_proteinas = load_proteins_fasta(ref_fasta, target_bases=target_bases)
    dbf_groups = {}
    resumo = {"aceitas": 0, "rejeitadas": []}

    with open(input_file, "r") as DBSNP, \
         open(output_fasta, "w") as DBSAIDA, \
         open(output_tsv, "w") as DBRELACAO, \
         open(output_dbfinal, "w") as DBFINAL:

        write_relation_header(DBRELACAO)
        for lin in DBSNP:
            parsed = _parse_indel_line(lin)
            if not parsed:
                if not linha_ignoravel(lin):
                    resumo["rejeitadas"].append((lin.strip(), MOTIVO_FORMATO))
                continue

            np, snp_id, ref, pos1, var, alt, indel, tipo, extra_aas, ref2 = parsed
            # Texto da mutacao para a relacao: HGVS quando houver, senao a linha original
            _, hgvs_txt, _ = parse_hgvs_input_line(lin)
            mutacao = hgvs_txt or lin.strip()

            # Referencia e validada antes de mudar de grupo no dbfinal
            if np not in hash_proteinas:
                resumo["rejeitadas"].append((lin.strip(), f"protein {np} not found in reference"))
                continue

            aminoacidos = hash_proteinas[np].upper()
            fim = var if isinstance(var, int) else pos1
            if pos1 < 1 or fim < pos1 or fim > len(aminoacidos):
                resumo["rejeitadas"].append((lin.strip(), f"position out of protein bounds ({len(aminoacidos)} aa)"))
                continue
            ref_codigo = codigo_aminoacido(ref)
            if ref_codigo is None or ref_codigo != aminoacidos[pos1 - 1]:
                resumo["rejeitadas"].append(
                    (lin.strip(), f"declared WT {ref} does not match reference {aminoacidos[pos1 - 1]} at position {pos1}")
                )
                continue
            # Residuo informado na segunda ponta do intervalo tambem precisa bater com a referencia
            if ref2 and isinstance(var, int) and codigo_aminoacido(ref2) != aminoacidos[var - 1]:
                resumo["rejeitadas"].append(
                    (lin.strip(), f"declared WT {ref2} does not match reference {aminoacidos[var - 1]} at position {var}")
                )
                continue
            if extra_aas is None:
                resumo["rejeitadas"].append((lin.strip(), "inserted residue is not a valid amino acid"))
                continue
            # Insercao fica entre dois residuos vizinhos; outro intervalo apagaria residuos sem aviso
            if indel == "ins" and var != pos1 + 1:
                resumo["rejeitadas"].append((lin.strip(), "insertion requires adjacent positions"))
                continue

            generated = 0
            pieces = []

            # Caso 1: delecao simples
            if var == "del" and alt is None:
                aa = aminoacidos[pos1 - 1]
                aminoacidos_del = aminoacidos[:pos1 - 1] + "x" + aminoacidos[pos1:]
                for pep, pep_pos in digest_tryptic(aminoacidos_del, case_sensitive=True):
                    if "x" not in pep:
                        continue
                    pepref = pep.replace("x", aa)
                    pep = pep.replace("x", "")
                    if 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, pep, pepref)
                        pieces.append(pep)

            # Caso 2: delecao e insercao
            elif var == "del" and alt == "ins":
                referencia = aminoacidos
                aminoacidos_mut = aminoacidos[:pos1 - 1] + "".join(extra_aas) + aminoacidos[pos1:]
                count, emitted = _emit_mutated_peptides(
                    aminoacidos_mut, np, snp_id, mutacao, lambda _: _reference_peptide(referencia, pos1), DBSAIDA, DBRELACAO
                )
                generated += count
                pieces.extend(emitted)

            # Caso 3: apenas insercao
            elif indel == "ins":
                pos2 = var
                aminoacidos_mut = aminoacidos[:pos1] + "".join(extra_aas) + aminoacidos[pos2 - 1:]
                count, emitted = _emit_mutated_peptides(
                    aminoacidos_mut, np, snp_id, mutacao, lambda p: re.sub(r"[a-z]+", "", p), DBSAIDA, DBRELACAO
                )
                generated += count
                pieces.extend(emitted)

            # Caso 4: delecao de intervalo
            elif indel == "del" and tipo is None and isinstance(var, int):
                pos2 = var
                referencia = aminoacidos
                aminoacidos_del = aminoacidos[:pos1 - 1] + "x" + aminoacidos[pos2:]
                for pep, pep_pos in digest_tryptic(aminoacidos_del, case_sensitive=True):
                    if "x" not in pep:
                        continue
                    pep = pep.replace("x", "")
                    pepref = _reference_peptide(referencia, pos1)
                    if 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, pep, pepref)
                        pieces.append(pep)

            # Caso 5: indel complexo (del + ins de intervalo)
            else:
                if not isinstance(var, int):
                    resumo["rejeitadas"].append((lin.strip(), MOTIVO_FORMATO))
                    continue
                pos2 = var
                referencia = aminoacidos
                aminoacidos_mut = aminoacidos[:pos1 - 1] + "".join(extra_aas) + aminoacidos[pos2:]
                count, emitted = _emit_mutated_peptides(
                    aminoacidos_mut, np, snp_id, mutacao, lambda _: _reference_peptide(referencia, pos1), DBSAIDA, DBRELACAO
                )
                generated += count
                pieces.extend(emitted)

            # Linha so conta como aceita depois de gerar o peptideo
            if generated:
                resumo["aceitas"] += 1
                dbf_groups.setdefault(np, []).extend(pieces)
            else:
                resumo["rejeitadas"].append((lin.strip(), REASON_NO_PEPTIDE))

        for prot_id, peps in dbf_groups.items():
            write_fasta(DBFINAL, prot_id, "".join(peps))

    if resumo["rejeitadas"]:
        logger.warning(
            f"{len(resumo['rejeitadas'])} linha(s) rejeitada(s), {resumo['aceitas']} aceita(s): "
            + "; ".join(f"{linha} ({motivo})" for linha, motivo in resumo["rejeitadas"][:20])
        )
    return resumo
