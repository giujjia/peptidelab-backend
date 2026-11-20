import uuid
import json
import logging
import pandas as pd
from app.core.config import settings
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.sync_database import SyncSessionLocal
from app.models.async_task import AsyncTask
from app.services.task_status import atualizar_task
from app.services.task_attempt import TentativaObsoleta
from app.services.analysis_session import obter_sessao

logger = logging.getLogger(__name__)


def _session_volume_error(session, extra_rows: int, extra_cells: int) -> Optional[str]:
    existing_rows = 0
    existing_cells = 0
    for name in session.sheets.keys():
        summary = session.sheet_summary(name)
        if summary:
            r = summary["row_count"]
            existing_rows += r
            existing_cells += r * len(summary["columns"])
    total_rows = existing_rows + extra_rows
    total_cells = existing_cells + extra_cells
    if total_rows > settings.ANALYSIS_MAX_ROWS or total_cells > settings.ANALYSIS_MAX_CELLS:
        return (
            f"Result would exceed session limit ({total_rows} rows, {total_cells} cells). "
            f"Maximum: {settings.ANALYSIS_MAX_ROWS} rows and {settings.ANALYSIS_MAX_CELLS} cells."
        )
    return None


def _atualizar(task_id: str, **kwargs):
    """Atualiza a task com a sessao deste modulo"""
    atualizar_task(task_id, session_factory=SyncSessionLocal, **kwargs)


def mapear_multiplas_origens(df_ref: pd.DataFrame, col_chave: str, col_valor: str) -> dict:
    """Chave -> todos os valores distintos na ordem de aparicao, unidos por '|'"""
    mapa = {}
    for chave, valor in zip(df_ref[col_chave], df_ref[col_valor]):
        if pd.isna(chave) or pd.isna(valor) or str(valor).strip() == "":
            continue
        valores = mapa.setdefault(chave, [])
        if str(valor) not in valores:
            valores.append(str(valor))
    return {chave: "|".join(valores) for chave, valores in mapa.items()}


def linhas_do_cruzamento(chaves_a: pd.Series, chaves_b: pd.Series) -> int:
    """Linhas de um merge inner: soma, por chave, de ocorrencias em A vezes ocorrencias em B"""
    # pandas junta chaves vazias entre si, por isso elas tambem contam
    conta_a = chaves_a.value_counts(dropna=False)
    conta_b = chaves_b.value_counts(dropna=False)
    return int(conta_a.mul(conta_b, fill_value=0).sum())


async def criar_task(
    db: AsyncSession,
    session_id: str,
    sheet_a: str,
    sheet_b: str,
    col_key: str,
    user_id: Optional[str] = None,
) -> str:
    """Registra uma nova task de comparacao no banco de dados com status pending"""
    task_id = str(uuid.uuid4())
    payload = {
        "sheet_a": sheet_a,
        "sheet_b": sheet_b,
        "col_key": col_key
    }
    task = AsyncTask(
        id=task_id,
        user_id=user_id,
        task_type="compare",
        session_id=session_id,
        status="pending",
        payload=json.dumps(payload),
        max_attempts=3
    )
    db.add(task)
    await db.commit()
    return task_id

async def obter_status(db: AsyncSession, task_id: str, user_id: Optional[str] = None) -> Optional[dict]:
    """Recupera o status de uma task diretamente do banco de dados com validação de ownership"""
    task = await db.get(AsyncTask, task_id)
    if not task:
        return None
    if task.user_id and task.user_id != user_id:
        return None
    res = {
        "status": task.status,
        "error": task.error,
        "nova_aba": None
    }
    if task.result_metadata:
        try:
            meta = json.loads(task.result_metadata)
            res["nova_aba"] = meta.get("nova_aba")
        except Exception:
            pass
    return res

def run_compare(
    task_id: str,
    session_id: str,
    sheet_a: str,
    sheet_b: str,
    col_key: str,
    user_id: Optional[str] = None,
):
    """Realiza a interseção entre duas planilhas em background"""
    session = obter_sessao(session_id, user_id=user_id)
    if not session:
        _atualizar(task_id, status="error", error="Session expired or not found")
        return

    df_a = session.sheets.get(sheet_a)
    df_b = session.sheets.get(sheet_b)

    if df_a is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_a}' not found")
        return
    if df_b is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_b}' not found")
        return

    if col_key not in df_a.columns:
        _atualizar(task_id, status="error", error=f"Column '{col_key}' not found in '{sheet_a}'")
        return
    if col_key not in df_b.columns:
        _atualizar(task_id, status="error", error=f"Column '{col_key}' not found in '{sheet_b}'")
        return

    # Cruzamento por chave multiplica as linhas repetidas; o volume previsto e conferido antes
    previstas = linhas_do_cruzamento(df_a[col_key], df_b[col_key])
    colunas = len(df_a.columns) + len(df_b.columns) - 1
    if previstas > settings.ANALYSIS_MAX_ROWS or previstas * colunas > settings.ANALYSIS_MAX_CELLS:
        _atualizar(task_id, status="error", error=(
            f"Comparison would produce {previstas} rows ({previstas * colunas} cells), above the limit of "
            f"{settings.ANALYSIS_MAX_ROWS} rows or {settings.ANALYSIS_MAX_CELLS} cells. Use a more specific key."))
        return

    try:
        _atualizar(task_id, status="running")

        sufixo_a = f"_{sheet_a}"
        sufixo_b = f"_{sheet_b}"

        df_resultado = pd.merge(
            df_a,
            df_b,
            on=col_key,
            how="inner",
            suffixes=(sufixo_a, sufixo_b)
        )

        err_vol = _session_volume_error(session, len(df_resultado), df_resultado.size)
        if err_vol:
            _atualizar(task_id, status="error", error=err_vol)
            return

        nome_base = f"intersect_{sheet_a}_{sheet_b}"
        nome_aba = session.sheets.criar_aba_livre(nome_base, df_resultado)

        _atualizar(task_id, status="done", nova_aba=nome_aba)
        logger.info(f"Compare task {task_id} concluida — {len(df_resultado)} linhas na intersecao")
    except TentativaObsoleta as e:
        logger.info(f"Compare task {task_id}: resultado descartado, {e}")
    except Exception as e:
        logger.error(f"Erro no compare: {e}", exc_info=True)
        _atualizar(task_id, status="error", error="Error during dataset comparison")

async def criar_crossval_task(
    db: AsyncSession,
    session_id: str,
    sheet_a: str,
    sheet_b: str,
    join_keys: list,
    score_col_a: str,
    score_col_b: str,
    margin_percentage: float,
    higher_is_better: bool,
    classification_threshold: float = 0.95,
    user_id: Optional[str] = None,
) -> str:
    """Registra uma task de cross-validation no banco com suporte ao limiar tau"""
    task_id = str(uuid.uuid4())
    payload = {
        "sheet_a": sheet_a,
        "sheet_b": sheet_b,
        "join_keys": join_keys,
        "score_col_a": score_col_a,
        "score_col_b": score_col_b,
        "margin_percentage": margin_percentage,
        "higher_is_better": higher_is_better,
        "classification_threshold": classification_threshold
    }
    task = AsyncTask(
        id=task_id,
        user_id=user_id,
        task_type="crossval",
        session_id=session_id,
        status="pending",
        payload=json.dumps(payload),
        max_attempts=3
    )
    db.add(task)
    await db.commit()
    return task_id

def run_cross_validate(
    task_id: str,
    session_id: str,
    sheet_a: str,
    sheet_b: str,
    join_keys: list,
    score_col_a: str,
    score_col_b: str,
    margin_percentage: float,
    higher_is_better: bool,
    classification_threshold: float = 0.95,
    user_id: Optional[str] = None,
):
    """Realiza a validacao cruzada entre duas planilhas com left join na b"""
    session = obter_sessao(session_id, user_id=user_id)
    if not session:
        _atualizar(task_id, status="error", error="Session expired or not found")
        return

    df_a = session.sheets.get(sheet_a)
    df_b = session.sheets.get(sheet_b)

    if df_a is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_a}' not found")
        return
    if df_b is None:
        _atualizar(task_id, status="error", error=f"Sheet '{sheet_b}' not found")
        return

    for key in join_keys:
        if key not in df_a.columns:
            _atualizar(task_id, status="error", error=f"Join key '{key}' not found in '{sheet_a}'")
            return
        if key not in df_b.columns:
            _atualizar(task_id, status="error", error=f"Join key '{key}' not found in '{sheet_b}'")
            return

    if score_col_a not in df_a.columns:
        _atualizar(task_id, status="error", error=f"Score column '{score_col_a}' not found in '{sheet_a}'")
        return
    if score_col_b not in df_b.columns:
        _atualizar(task_id, status="error", error=f"Score column '{score_col_b}' not found in '{sheet_b}'")
        return

    try:
        _atualizar(task_id, status="running")

        # Scores numericos antes de ordenar: texto ordenaria "9" antes de "10"
        df_b_num = df_b.copy()
        df_b_num[score_col_b] = pd.to_numeric(df_b_num[score_col_b], errors="coerce")
        df_a_num = df_a.copy()
        df_a_num[score_col_a] = pd.to_numeric(df_a_num[score_col_a], errors="coerce")

        # Melhor candidato alvo por espectro
        df_b_clean = (
            df_b_num.dropna(subset=[score_col_b])
            .sort_values(score_col_b, ascending=not higher_is_better, kind="stable")
            .drop_duplicates(subset=join_keys, keep="first")
        )
        # Melhor referencia por espectro: o alvo precisa superar a referencia mais forte
        df_a_clean = (
            df_a_num.dropna(subset=[score_col_a])
            .sort_values(score_col_a, ascending=not higher_is_better, kind="stable")
            .drop_duplicates(subset=join_keys, keep="first")
        )

        # Mantem tudo de df_b_clean (Rodada 2 - Variante) e traz os scores de df_a (Rodada 1 - Selvagem)
        df_resultado = pd.merge(
            df_b_clean,
            df_a_clean,
            on=join_keys,
            how="left",
            suffixes=("_R2", "_R1")
        )

        # Trata as colunas de score no df_resultado
        actual_score_b = score_col_b if score_col_b not in df_a.columns else score_col_b + "_R2"
        actual_score_a = score_col_a if score_col_a not in df_b.columns else score_col_a + "_R1"
        
        if actual_score_b not in df_resultado.columns:
            actual_score_b = score_col_b
        if actual_score_a not in df_resultado.columns:
            actual_score_a = score_col_a

        # Espectro sem referencia em R1 segue a regra anterior (referencia 0), agora explicitada
        tem_ref = df_resultado[actual_score_a].notna()
        df_resultado["Reference_Status"] = tem_ref.map({True: "with_reference", False: "without_reference"})
        score_ref = df_resultado[actual_score_a].fillna(0)

        # Metricas exploratorias; razao e ganho ficam vazios sem referencia ou com referencia zero
        ref_series_non_zero = df_resultado[actual_score_a].where(df_resultado[actual_score_a] != 0)
        df_resultado["Score_Difference"] = df_resultado[actual_score_b] - score_ref
        df_resultado["Score_Ratio"] = (df_resultado[actual_score_b] / ref_series_non_zero).round(4)
        df_resultado["Score_Gain_Percent"] = (((df_resultado[actual_score_b] - ref_series_non_zero) / ref_series_non_zero) * 100).round(2)

        if higher_is_better:
            mask = df_resultado[actual_score_b] > score_ref * (1 + (margin_percentage / 100))
        else:
            mask = df_resultado[actual_score_b] < score_ref * (1 - (margin_percentage / 100))

        if classification_threshold is not None:
            if higher_is_better:
                mask = mask & (df_resultado[actual_score_b] > classification_threshold)
            else:
                mask = mask & (df_resultado[actual_score_b] < classification_threshold)

        # Suporte a filtros multicritério adicionais
        cols_b_lower = {c.lower(): c for c in df_b.columns}
        cols_a_lower = {c.lower(): c for c in df_a.columns}

        # 0. Exclusao de re-identificacoes (PeptideSequence_MUT != PeptideSequence_WT)
        seq_col_b = next((cols_b_lower[k] for k in ["peptidesequence", "sequence", "peptide", "seq"] if k in cols_b_lower), None)
        seq_col_a = next((cols_a_lower[k] for k in ["peptidesequence", "sequence", "peptide", "seq"] if k in cols_a_lower), None)
        if seq_col_b and seq_col_a:
            col_b_s = seq_col_b if seq_col_b not in df_a.columns else seq_col_b + "_R2"
            col_a_s = seq_col_a if seq_col_a not in df_b.columns else seq_col_a + "_R1"
            if col_b_s in df_resultado.columns and col_a_s in df_resultado.columns:
                mask = mask & (df_resultado[col_b_s].astype(str).str.strip().str.upper() != df_resultado[col_a_s].astype(str).str.strip().str.upper())

        # 1. Checagem de Peaks Matched (MUT >= WT)
        peak_col_b = next((cols_b_lower[k] for k in ["peaks_matched", "peaks", "peaksmatched", "matched_peaks"] if k in cols_b_lower), None)
        peak_col_a = next((cols_a_lower[k] for k in ["peaks_matched", "peaks", "peaksmatched", "matched_peaks"] if k in cols_a_lower), None)
        if peak_col_b and peak_col_a:
            col_b_p = peak_col_b if peak_col_b not in df_a.columns else peak_col_b + "_R2"
            col_a_p = peak_col_a if peak_col_a not in df_b.columns else peak_col_a + "_R1"
            if col_b_p in df_resultado.columns and col_a_p in df_resultado.columns:
                p_b = pd.to_numeric(df_resultado[col_b_p], errors='coerce').fillna(0)
                p_a = pd.to_numeric(df_resultado[col_a_p], errors='coerce').fillna(0)
                mask = mask & (p_b >= p_a)

        # 2. Checagem de Erro de Massa PPM (|PPM_MUT| <= |PPM_WT|)
        ppm_col_b = next((cols_b_lower[k] for k in ["ppm", "ppm_error", "mass_error_ppm", "error_ppm"] if k in cols_b_lower), None)
        ppm_col_a = next((cols_a_lower[k] for k in ["ppm", "ppm_error", "mass_error_ppm", "error_ppm"] if k in cols_a_lower), None)
        if ppm_col_b and ppm_col_a:
            col_b_ppm = ppm_col_b if ppm_col_b not in df_a.columns else ppm_col_b + "_R2"
            col_a_ppm = ppm_col_a if ppm_col_a not in df_b.columns else ppm_col_a + "_R1"
            if col_b_ppm in df_resultado.columns and col_a_ppm in df_resultado.columns:
                ppm_b = pd.to_numeric(df_resultado[col_b_ppm], errors='coerce').abs().fillna(float('inf'))
                ppm_a = pd.to_numeric(df_resultado[col_a_ppm], errors='coerce').abs().fillna(float('inf'))
                mask = mask & (ppm_b <= ppm_a)

        # 3. Normalizacao de loci e intersecção nao vazia (Loci_MUT & Loci_WT != empty)
        loc_col_b = next((cols_b_lower[k] for k in ["theproteinlocci", "protein_id", "locus", "proteins"] if k in cols_b_lower), None)
        loc_col_a = next((cols_a_lower[k] for k in ["theproteinlocci", "protein_id", "locus", "proteins"] if k in cols_a_lower), None)
        if loc_col_b and loc_col_a:
            col_b_l = loc_col_b if loc_col_b not in df_a.columns else loc_col_b + "_R2"
            col_a_l = loc_col_a if loc_col_a not in df_b.columns else loc_col_a + "_R1"
            if col_b_l in df_resultado.columns and col_a_l in df_resultado.columns:
                def parse_clean_set(val):
                    if pd.isna(val):
                        return set()
                    parts = str(val).split('|')
                    return {p.strip().split('.')[0] for p in parts if p.strip() and not p.strip().startswith(('contaminant', 'Reverse', 'decoy'))}

                s_b = df_resultado[col_b_l].apply(parse_clean_set)
                s_a = df_resultado[col_a_l].apply(parse_clean_set)
                # Com referencia, exige intersecao nao vazia; sem referencia o criterio nao se aplica
                overlap_mask = [
                    len(sb.intersection(sa)) > 0 if ref else True
                    for sb, sa, ref in zip(s_b, s_a, tem_ref)
                ]
                mask = mask & pd.Series(overlap_mask, index=df_resultado.index)

        df_filtrado = df_resultado[mask].copy()

        # ID Mapping opcional
        if session.dbpepmutref is not None:
            db_cols_lower = {c.lower(): c for c in session.dbpepmutref.columns}
            seq_col_db = None
            for cand in ["peptidesequence", "sequence", "peptide", "seq"]:
                if cand in db_cols_lower:
                    seq_col_db = db_cols_lower[cand]
                    break
            
            if seq_col_db:
                # procura col seq no filtrado
                # Depois do merge a sequencia do alvo pode ter sufixo _R2
                res_cols_lower = {c.lower(): c for c in df_filtrado.columns}
                seq_col_res = None
                for cand in ["peptidesequence", "sequence", "peptide", "seq"]:
                    for nome in (cand, cand + "_r2"):
                        if nome in res_cols_lower:
                            seq_col_res = res_cols_lower[nome]
                            break
                    if seq_col_res:
                        break
                
                if seq_col_res:
                    # Mapear Protein Id e SNP
                    mapping_prot = {}
                    mapping_snp = {}
                    
                    prot_col_db = None
                    for cand in ["theproteinlocci", "proteinid", "protein_id", "protein", "locus", "id"]:
                        if cand in db_cols_lower:
                            prot_col_db = db_cols_lower[cand]
                            break
                            
                    snp_col_db = None
                    for cand in ["snpid", "snp_id", "snp"]:
                        if cand in db_cols_lower:
                            snp_col_db = db_cols_lower[cand]
                            break
                            
                    # Peptideo com varias origens lista todas, separadas por '|'
                    if prot_col_db:
                        mapping_prot = mapear_multiplas_origens(session.dbpepmutref, seq_col_db, prot_col_db)
                        df_filtrado["Protein_ID_Mapped"] = df_filtrado[seq_col_res].map(mapping_prot)
                    if snp_col_db:
                        mapping_snp = mapear_multiplas_origens(session.dbpepmutref, seq_col_db, snp_col_db)
                        df_filtrado["SNP_ID_Mapped"] = df_filtrado[seq_col_res].map(mapping_snp)

        err_vol = _session_volume_error(session, len(df_filtrado), df_filtrado.size)
        if err_vol:
            _atualizar(task_id, status="error", error=err_vol)
            return

        nome_base = f"crossval_{sheet_b}"
        nome_aba = session.sheets.criar_aba_livre(nome_base, df_filtrado)

        _atualizar(task_id, status="done", nova_aba=nome_aba)
        logger.info(f"CrossVal task {task_id} concluida — {len(df_filtrado)} linhas validadas")
    except TentativaObsoleta as e:
        logger.info(f"CrossVal task {task_id}: resultado descartado, {e}")
    except Exception as e:
        logger.error(f"Erro no crossval: {e}", exc_info=True)
        _atualizar(task_id, status="error", error="Error during cross-validation")
