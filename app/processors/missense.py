import re
import logging
from app.processors.utils import (
    MOTIVO_FORMATO, REASON_NO_PEPTIDE, linha_ignoravel, hgvs_residues,
    codigo_aminoacido, load_proteins_fasta, parse_hgvs_input_line, write_fasta,
    write_relation_header, write_relation_row
)

logger = logging.getLogger(__name__)

def _parse_missense_line(lin: str):
    """
    Parse HGVS line (e.g., 'NP_000123.1:p.Arg175His' or 'rs123\tNP_000123.1:p.Arg175His')
    or fallback space/tab separated line (e.g., 'NP_000006.2 rs1208 Arg 268 Ile').
    Returns (id_np, snp_id, ref_aa, pos, alt_aa, mutacao_str) or None.
    """
    lin = lin.strip().replace('\r', '')
    if not lin:
        return None

    acc, hgvs, rs_id = parse_hgvs_input_line(lin)
    if acc and hgvs:
        re_mut = re.compile(r"^p\.([a-zA-Z]+)(\d+)([a-zA-Z\*]+)$")
        m = re_mut.match(hgvs)
        if m:
            id_np = acc.split('.')[0]
            ref_aa = m.group(1)
            pos = int(m.group(2))
            alt_aa = m.group(3)
            mut_str = f"p.{ref_aa}{pos}{alt_aa}"
            return id_np, rs_id, ref_aa, pos, alt_aa, mut_str

    parts = [p.strip() for p in re.split(r'[\t\s]+', lin) if p.strip()]
    if len(parts) >= 3:
        id_np = parts[0].split('.')[0]
        pos = None
        ref_aa = ""
        alt_aa = ""
        snp_id = "unk"
        for p in parts[1:]:
            if p.startswith("rs"):
                snp_id = p
            elif p.isdigit():
                pos = int(p)
            elif len(p) <= 4 and not pos:
                ref_aa = p
            elif len(p) <= 4 and pos:
                alt_aa = p

        if id_np and pos:
            mut_str = f"p.{ref_aa}{pos}{alt_aa}"
            return id_np, snp_id, ref_aa, pos, alt_aa, mut_str

    return None

def process_missense(input_file: str, ref_fasta: str, output_fasta: str, output_tsv: str, dbfinal_path: str):
    target_bases = set()
    with open(input_file, "r") as f:
        for lin in f:
            parsed = _parse_missense_line(lin)
            if parsed:
                target_bases.add(parsed[0])
    hash_proteinas = load_proteins_fasta(ref_fasta, target_bases=target_bases)

    concat_peptideo = ""
    prev_id = None
    resumo = {"aceitas": 0, "rejeitadas": []}

    with open(input_file, 'r') as DBSNP, \
         open(output_fasta, 'w') as DBSAIDA, \
         open(output_tsv, 'w') as DBRELACAO, \
         open(dbfinal_path, 'w') as DBFINAL:

        write_relation_header(DBRELACAO)
        for lin in DBSNP:
            parsed = _parse_missense_line(lin)
            if not parsed:
                if not linha_ignoravel(lin):
                    resumo["rejeitadas"].append((lin.strip(), MOTIVO_FORMATO))
                continue

            id_, snp, ref, pos, alt, mutacao = parsed

            if id_ not in hash_proteinas:
                resumo["rejeitadas"].append((lin.strip(), f"protein {id_} not found in reference"))
                continue
            aminoacidos = hash_proteinas[id_].upper()
            if pos > len(aminoacidos) or pos < 1:
                resumo["rejeitadas"].append((lin.strip(), f"position {pos} out of protein bounds ({len(aminoacidos)} aa)"))
                continue
            ref_codigo = codigo_aminoacido(ref)
            if ref_codigo is None or ref_codigo != aminoacidos[pos - 1]:
                resumo["rejeitadas"].append(
                    (lin.strip(), f"declared WT {ref or '?'} does not match reference {aminoacidos[pos - 1]} at position {pos}")
                )
                continue
            # Um unico residuo valido; codigo desconhecido ou em caixa trocada nao entra literal na proteina
            alt_code = hgvs_residues(alt)
            if alt_code is None or len(alt_code) != 1:
                resumo["rejeitadas"].append((lin.strip(), f"mutant allele {alt or '?'} is not a valid amino acid"))
                continue
            if alt_code == ref_codigo:
                resumo["rejeitadas"].append((lin.strip(), "synonymous variant does not change the peptide"))
                continue
            reason = REASON_NO_PEPTIDE

            aminoacidos_mut = aminoacidos[:pos - 1] + alt_code + aminoacidos[pos:]

            # Tryptic digestion with Proline rule
            peptides = []
            start = 0
            for i in range(len(aminoacidos_mut)):
                if aminoacidos_mut[i] in ['R', 'K']:
                    if i + 1 < len(aminoacidos_mut) and aminoacidos_mut[i+1] == 'P':
                        continue
                    peptides.append((aminoacidos_mut[start:i+1], start))
                    start = i + 1
            if start < len(aminoacidos_mut):
                peptides.append((aminoacidos_mut[start:], start))

            # Find the mutated peptide
            for pep_seq, pep_start in peptides:
                pep_end = pep_start + len(pep_seq)

                # Se a mutacao ocorreu dentro desse peptideo
                if pep_start <= pos - 1 < pep_end:
                    pepmutado = pep_seq

                    # Handle stop codon truncation
                    if 'Z' in pepmutado:
                        z_index = pepmutado.index('Z')
                        pepmutado = pepmutado[:z_index]
                        if len(pepmutado) == 0:
                            reason = "stop codon at the start of the peptide"
                            break

                    if 7 <= len(pepmutado) <= 35:
                        reason = None
                        pepref = aminoacidos[pep_start:pep_start+len(pepmutado)]

                        write_fasta(DBSAIDA, id_, pepmutado)

                        if prev_id and prev_id != id_:
                            write_fasta(DBFINAL, prev_id, concat_peptideo)
                            concat_peptideo = ""

                        prev_id = id_
                        concat_peptideo += pepmutado

                        write_relation_row(DBRELACAO, id_, snp, mutacao, pep_start + 1, pepmutado, pepref)
                    else:
                        reason = f"tryptic peptide length {len(pepmutado)} aa is outside 7 to 35"

                    break

            # Linha so conta como aceita depois de gerar o peptideo
            if reason:
                resumo["rejeitadas"].append((lin.strip(), reason))
            else:
                resumo["aceitas"] += 1

        if prev_id:
            write_fasta(DBFINAL, prev_id, concat_peptideo)

    if resumo["rejeitadas"]:
        logger.warning(
            f"{len(resumo['rejeitadas'])} linha(s) rejeitada(s), {resumo['aceitas']} aceita(s): "
            + "; ".join(f"{linha} ({motivo})" for linha, motivo in resumo["rejeitadas"][:20])
        )
    return resumo
