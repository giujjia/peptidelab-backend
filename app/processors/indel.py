import re
import logging
from app.processors.utils import (
    MOTIVO_FORMATO, REASON_NO_PEPTIDE, linha_ignoravel, hgvs_residues,
    codigo_aminoacido, load_proteins_fasta, parse_hgvs_input_line, write_fasta,
    write_relation_header, write_relation_row
)

logger = logging.getLogger(__name__)

RE_INDEL_DEL_SINGLE = re.compile(r"^p\.([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_DEL_RANGE  = re.compile(r"^p\.([a-zA-Z]+)(\d+)_([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_INS        = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?ins([a-zA-Z]+)$", re.IGNORECASE)
RE_INDEL_DELINS     = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?delins([a-zA-Z]+)$", re.IGNORECASE)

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
    """Trunca peptideo no stop (z), retorna None se fora do tamanho valido"""
    pos = peptideo.find("z")
    if pos == -1:
        return None
    pep = peptideo[:pos]
    return pep if 7 <= len(pep) <= 35 else None

def _sitio_triptico(peptideo: str) -> str:
    """Filtra apenas fragmentos tripticos validos (7-35 aa)"""
    resultado = ""
    for match in re.finditer(r"([^RK]+[RK]?)", peptideo, re.IGNORECASE):
        pep = match.group(0)
        if 7 <= len(pep) <= 35:
            resultado += pep
    return resultado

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
    prev_id = None
    concat_peptideo = ""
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

            aminoacidos = hash_proteinas[np]
            fim = var if isinstance(var, int) else pos1
            if pos1 < 1 or fim < pos1 or fim > len(aminoacidos):
                resumo["rejeitadas"].append((lin.strip(), f"position out of protein bounds ({len(aminoacidos)} aa)"))
                continue
            ref_codigo = codigo_aminoacido(ref)
            if ref_codigo is None or ref_codigo != aminoacidos[pos1 - 1].upper():
                resumo["rejeitadas"].append(
                    (lin.strip(), f"declared WT {ref} does not match reference {aminoacidos[pos1 - 1]} at position {pos1}")
                )
                continue
            # Residuo informado na segunda ponta do intervalo tambem precisa bater com a referencia
            if ref2 and isinstance(var, int) and codigo_aminoacido(ref2) != aminoacidos[var - 1].upper():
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

            if prev_id and prev_id != np:
                if concat_peptideo:
                    write_fasta(DBFINAL, prev_id, concat_peptideo)
                concat_peptideo = ""
            generated = 0

            # Caso 1: delecao simples
            if var == "del" and alt is None:
                aminoacidos = aminoacidos[:pos1 - 1] + "x" + aminoacidos[pos1:]
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]+", pep):
                        continue
                    pep_pos = aminoacidos.index(pep)
                    aa = hash_proteinas[np][pos1 - 1]
                    pepref = pep.replace("x", aa)
                    pep = pep.replace("x", "")
                    if 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, pep, pepref)
                        concat_peptideo += pep

            # Caso 2: delecao e insercao
            elif var == "del" and alt == "ins":
                referencia = aminoacidos
                seq1 = aminoacidos[:pos1 - 1]
                seq2 = aminoacidos[pos1:]
                seq1 += "".join(extra_aas)
                aminoacidos = seq1 + seq2
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]+", pep):
                        continue
                    if "z" in pep:
                        pep = _stop_codon(pep)
                        if not pep:
                            continue
                    if re.search(r"[rk]", pep):
                        pep = _sitio_triptico(pep)
                    peptideos = list(referencia)
                    peptideos[pos1 - 1] = peptideos[pos1 - 1].lower()
                    referencia_marcada = "".join(peptideos)
                    pepref = ""
                    for ref_match in re.finditer(r"([^RK]+[RK]?)", referencia_marcada):
                        ref_pep = ref_match.group(1)
                        if re.search(r"[a-z]", ref_pep):
                            pepref = ref_pep
                    if pep and 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            # Busca a partir do trecho alterado: sequencia repetida antes na proteina nao conta
                            pep_pos = aminoacidos.find(p, match.start())
                            write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, p, pepref)
                        concat_peptideo += pep

            # Caso 3: apenas insercao
            elif indel == "ins":
                pos2 = var
                seq1 = aminoacidos[:pos1]
                seq2 = aminoacidos[pos2 - 1:]
                seq1 += "".join(extra_aas)
                aminoacidos = seq1 + seq2
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]", pep):
                        continue
                    pepref = re.sub(r"[a-z]+", "", pep)
                    if "z" in pep:
                        pep = _stop_codon(pep)
                        if not pep:
                            continue
                    if re.search(r"[rk]", pep):
                        pep = _sitio_triptico(pep)
                    if pep and 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            # Busca a partir do trecho alterado: sequencia repetida antes na proteina nao conta
                            pep_pos = aminoacidos.find(p, match.start())
                            write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, p, pepref)
                        concat_peptideo += pep

            # Caso 4: delecao de intervalo
            elif indel == "del" and tipo is None and isinstance(var, int):
                pos2 = var
                referencia = aminoacidos
                seq1 = aminoacidos[:pos1 - 1] + "x"
                seq2 = aminoacidos[pos2:]
                aminoacidos = seq1 + seq2
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]+", pep):
                        continue
                    pep_pos = aminoacidos.index(pep)
                    pep = pep.replace("x", "")
                    peptideos = list(referencia)
                    peptideos[pos1 - 1] = peptideos[pos1 - 1].lower()
                    referencia_marcada = "".join(peptideos)
                    pepref = ""
                    for ref_match in re.finditer(r"([^RK]+[RK]?)", referencia_marcada):
                        ref_pep = ref_match.group(1)
                        if re.search(r"[a-z]", ref_pep):
                            pepref = ref_pep
                    if 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, pep, pepref)
                        concat_peptideo += pep

            # Caso 5: indel complexo (del + ins de intervalo)
            else:
                if not isinstance(var, int):
                    resumo["rejeitadas"].append((lin.strip(), MOTIVO_FORMATO))
                    continue
                pos2 = var
                referencia = aminoacidos
                seq1 = aminoacidos[:pos1 - 1]
                seq2 = aminoacidos[pos2:]
                seq1 += "".join(extra_aas)
                aminoacidos = seq1 + seq2
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]+", pep):
                        continue
                    if "z" in pep:
                        pep = _stop_codon(pep)
                        if not pep:
                            continue
                    if re.search(r"[rk]", pep):
                        pep = _sitio_triptico(pep)
                    peptideos = list(referencia)
                    peptideos[pos1 - 1] = peptideos[pos1 - 1].lower()
                    referencia_marcada = "".join(peptideos)
                    pepref = ""
                    for ref_match in re.finditer(r"([^RK]+[RK]?)", referencia_marcada):
                        ref_pep = ref_match.group(1)
                        if re.search(r"[a-z]", ref_pep):
                            pepref = ref_pep
                    if pep and 7 <= len(pep) <= 35:
                        write_fasta(DBSAIDA, np, pep)
                        generated += 1
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            # Busca a partir do trecho alterado: sequencia repetida antes na proteina nao conta
                            pep_pos = aminoacidos.find(p, match.start())
                            write_relation_row(DBRELACAO, np, snp_id, mutacao, pep_pos + 1, p, pepref)
                        concat_peptideo += pep

            # Linha so conta como aceita depois de gerar o peptideo
            if generated:
                resumo["aceitas"] += 1
            else:
                resumo["rejeitadas"].append((lin.strip(), REASON_NO_PEPTIDE))
            prev_id = np

        if prev_id and concat_peptideo:
            write_fasta(DBFINAL, prev_id, concat_peptideo)

    if resumo["rejeitadas"]:
        logger.warning(
            f"{len(resumo['rejeitadas'])} linha(s) rejeitada(s), {resumo['aceitas']} aceita(s): "
            + "; ".join(f"{linha} ({motivo})" for linha, motivo in resumo["rejeitadas"][:20])
        )
    return resumo
