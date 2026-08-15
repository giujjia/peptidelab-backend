import re
from app.processors.utils import amino_hash, parse_hgvs_input_line

RE_INDEL_DEL_SINGLE = re.compile(r"^p\.([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_DEL_RANGE  = re.compile(r"^p\.([a-zA-Z]+)(\d+)_([a-zA-Z]+)(\d+)del$", re.IGNORECASE)
RE_INDEL_INS        = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?ins([a-zA-Z]+)$", re.IGNORECASE)
RE_INDEL_DELINS     = re.compile(r"^p\.([a-zA-Z]+)(\d+)_?([a-zA-Z]*)(\d+)?delins([a-zA-Z]+)$", re.IGNORECASE)

def _parse_indel_line(lin: str):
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
            return np, rs_id, ref, pos1, "del", None, None, None, []

        m = RE_INDEL_DEL_RANGE.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            pos2 = int(m.group(4))
            return np, rs_id, ref, pos1, pos2, None, "del", None, []

        m = RE_INDEL_INS.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            pos2 = int(m.group(4)) if m.group(4) else pos1 + 1
            ins_str = m.group(5)
            ins_aas = [ins_str[i:i+3] for i in range(0, len(ins_str), 3)] if len(ins_str) % 3 == 0 else list(ins_str)
            return np, rs_id, ref, pos1, pos2, None, "ins", None, ins_aas

        m = RE_INDEL_DELINS.match(hgvs)
        if m:
            ref = m.group(1)
            pos1 = int(m.group(2))
            ins_str = m.group(5)
            ins_aas = [ins_str[i:i+3] for i in range(0, len(ins_str), 3)] if len(ins_str) % 3 == 0 else list(ins_str)
            return np, rs_id, ref, pos1, "del", "ins", None, None, ins_aas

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
        extra_aas = linhas[6:] if len(linhas) > 6 else []

        return np, snp_id, ref, pos1, var, alt, indel, tipo, extra_aas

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

def _carregar_proteinas(ref_fasta: str) -> dict:
    """Carrega proteinas NP do FASTA de referencia"""
    proteinas = {}
    idnp = None
    with open(ref_fasta, "r") as f:
        for lin in f:
            lin = lin.strip()
            if lin.startswith(">"):
                idnp = lin.split("|")[3].split(".")[0] if "|" in lin else lin[1:].split()[0].split(".")[0]
                proteinas[idnp] = ""
            elif idnp is not None:
                proteinas[idnp] += lin
    return proteinas

def process_indel(
    input_file: str,
    ref_fasta: str,
    output_fasta: str,
    output_tsv: str,
    output_dbfinal: str,
):
    """Processa mutacoes Indel usando referencia NP"""
    hash_proteinas = _carregar_proteinas(ref_fasta)
    prev_id = None
    concat_peptideo = ""

    with open(input_file, "r") as DBSNP, \
         open(output_fasta, "w") as DBSAIDA, \
         open(output_tsv, "w") as DBRELACAO, \
         open(output_dbfinal, "w") as DBFINAL:

        for lin in DBSNP:
            parsed = _parse_indel_line(lin)
            if not parsed:
                continue

            np, snp_id, ref, pos1, var, alt, indel, tipo, extra_aas = parsed

            if prev_id and prev_id != np:
                DBFINAL.write(f">{prev_id}\n{concat_peptideo}\n")
                concat_peptideo = ""

            if np not in hash_proteinas:
                continue

            aminoacidos = hash_proteinas[np]

            # Caso 1: delecao simples
            if var == "del" and alt is None:
                aminoacidos = aminoacidos[:pos1 - 1] + "x" + aminoacidos[pos1:]
                for match in re.finditer(r"([^RK]+[RK]?)", aminoacidos):
                    pep = match.group(1)
                    if not re.search(r"[a-z]+", pep):
                        continue
                    pep_pos = aminoacidos.index(pep)
                    aa = amino_hash.get(ref, ref[0].upper())
                    pepref = pep.replace("x", aa)
                    pep = pep.replace("x", "")
                    if pos1 == 1:
                        pep += pep[1:]
                    if 7 <= len(pep) <= 35:
                        DBSAIDA.write(f"{np}\n{pep}\n")
                        DBRELACAO.write(f"{np}\t{snp_id}\t{pep_pos}\n{pepref}\t{pep}\n")
                        concat_peptideo += pep

            # Caso 2: delecao e insercao
            elif var == "del" and alt == "ins":
                referencia = aminoacidos
                seq1 = aminoacidos[:pos1 - 1]
                seq2 = aminoacidos[pos1:]
                for item in extra_aas:
                    seq1 += amino_hash.get(item, item)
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
                    if pos1 == 1:
                        pep += pep[1:]
                    peptideos = list(referencia)
                    peptideos[pos1 - 1] = peptideos[pos1 - 1].lower()
                    referencia_marcada = "".join(peptideos)
                    pepref = ""
                    for ref_match in re.finditer(r"([^RK]+[RK]?)", referencia_marcada):
                        ref_pep = ref_match.group(1)
                        if re.search(r"[a-z]", ref_pep):
                            pepref = ref_pep
                    if pep and 7 <= len(pep) <= 35:
                        DBSAIDA.write(f"{np}\n{pep}\n")
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            pep_pos = 0 if pos1 == 1 else aminoacidos.find(p)
                            DBRELACAO.write(f"{np}\t{snp_id}\t{pep_pos}\n{pepref}\t{p}\n")
                        concat_peptideo += pep

            # Caso 3: apenas insercao
            elif indel == "ins":
                pos2 = var
                seq1 = aminoacidos[:pos1]
                seq2 = aminoacidos[pos2 - 1:]
                for item in extra_aas:
                    seq1 += amino_hash.get(item, item)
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
                    if pos1 == 1:
                        pep += pep[1:]
                    if pep and 7 <= len(pep) <= 35:
                        DBSAIDA.write(f"{np}\n{pep}\n")
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            pep_pos = 0 if pos1 == 1 else aminoacidos.find(p)
                            DBRELACAO.write(f"{np}\t{snp_id}\t{pep_pos}\n{pepref}\t{p}\n")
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
                    if pos1 == 1:
                        pep = pep[1:]
                    if 7 <= len(pep) <= 35:
                        DBSAIDA.write(f"{np}\n{pep}\n")
                        DBRELACAO.write(f"{np}\t{snp_id}\t{pep_pos}\n{pepref}\t{pep}\n")
                        concat_peptideo += pep

            # Caso 5: indel complexo (del + ins de intervalo)
            else:
                if not isinstance(var, int):
                    continue
                pos2 = var
                referencia = aminoacidos
                seq1 = aminoacidos[:pos1 - 1]
                seq2 = aminoacidos[pos2:]
                for item in extra_aas:
                    seq1 += amino_hash.get(item, item)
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
                    if pos1 == 1:
                        pep += pep[1:]
                    peptideos = list(referencia)
                    peptideos[pos1 - 1] = peptideos[pos1 - 1].lower()
                    referencia_marcada = "".join(peptideos)
                    pepref = ""
                    for ref_match in re.finditer(r"([^RK]+[RK]?)", referencia_marcada):
                        ref_pep = ref_match.group(1)
                        if re.search(r"[a-z]", ref_pep):
                            pepref = ref_pep
                    if pep and 7 <= len(pep) <= 35:
                        DBSAIDA.write(f"{np}\n{pep}\n")
                        for p_match in re.finditer(r"([^RK]+[RK]?)", pep, re.IGNORECASE):
                            p = p_match.group(1)
                            pep_pos = 0 if pos1 == 1 else aminoacidos.find(p)
                            DBRELACAO.write(f"{np}\t{snp_id}\t{pep_pos}\n{pepref}\t{p}\n")
                        concat_peptideo += pep

            prev_id = np

        if prev_id:
            DBFINAL.write(f">{prev_id}\n{concat_peptideo}\n")
