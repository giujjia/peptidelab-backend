import uuid
import time
import os
import collections.abc
import logging
import sqlite3
import pandas as pd
from typing import Dict, List, Optional, Any

logger = logging.getLogger(__name__)

# Nomes comuns para cada campo logico
COLUMN_ALIASES = {
    "locus": ["locus", "proteinid", "accession", "protein_id", "protein id"],
    "peptide_sequence": ["peptidesequence", "peptide_sequence", "sequence", "peptide", "peptide sequence"],
    "protein_locci": ["theproteinlocci", "proteinlocci", "protein_locci", "theprotein locci", "protein"],
}

# Permite override de STORAGE_PATH em testes
BASE_STORAGE = os.environ.get("TEST_STORAGE_PATH", "/app/storage")
SESSIONS_DIR = os.path.join(BASE_STORAGE, "sessions")

SESSION_TTL = 1800
# Retencao da sessao depois que a ultima tarefa termina
TASK_RETENTION = 24 * 3600

class DiskSheetsCache(collections.abc.MutableMapping):
    def __init__(self, db_path: str, criar: bool = True, store=None):
        if store is None:
            from app.services.session_store import SessionStore
            store = SessionStore(db_path, criar)
        self.store = store
        # Versao de cada aba lida por este objeto, usada para detectar escrita concorrente
        self._versoes_lidas: Dict[str, int] = {}

    def __contains__(self, key) -> bool:
        # Existencia pelo mapeamento, sem carregar a aba inteira
        return isinstance(key, str) and self.store.versao_aba(key) is not None

    def __getitem__(self, key: str):
        df, versao = self.store.ler_aba_versionada(key)
        if df is None:
            raise KeyError(key)
        self._versoes_lidas[key.lower()] = versao
        return df

    def __setitem__(self, key: str, value: pd.DataFrame):
        from app.services.task_attempt import posse_exclusiva
        # Posse conferida com a linha da task travada ate o fim da gravacao, sem janela entre as duas
        with posse_exclusiva():
            # Aba lida antes so e gravada se ninguem a alterou nesse intervalo
            versao = self.store.escrever_aba(key, value, versao_esperada=self._versoes_lidas.get(key.lower()))
        self._versoes_lidas[key.lower()] = versao

    def criar_aba_livre(self, nome_base: str, value: pd.DataFrame) -> str:
        """Grava value numa aba nova, com nome_base ou o primeiro sufixo livre, e devolve o nome"""
        from app.services.session_store import SheetVersionConflict
        from app.services.task_attempt import posse_exclusiva
        nome, contador = nome_base, 1
        while True:
            if nome not in self:
                try:
                    with posse_exclusiva():
                        versao = self.store.escrever_aba(nome, value, somente_nova=True)
                    self._versoes_lidas[nome.lower()] = versao
                    return nome
                except SheetVersionConflict:
                    # Outra tarefa criou a aba com este nome depois da checagem
                    pass
            nome = f"{nome_base}_{contador}"
            contador += 1

    def versao_lida(self, key: str) -> Optional[int]:
        return self._versoes_lidas.get(key.lower())

    def exigir_versao(self, key: str, versao: int) -> None:
        """Proxima gravacao da aba so acontece se ela ainda estiver na versao indicada"""
        self._versoes_lidas[key.lower()] = versao

    def __delitem__(self, key: str):
        self.store.deletar_aba(key)
        self._versoes_lidas.pop(key.lower(), None)

    def __iter__(self):
        return iter(self.store.listar_abas())

    def __len__(self):
        return len(self.store.listar_abas())

    def keys(self):
        return list(self.__iter__())

class AnalysisSession:
    """Sessao em disco para dados de uma analise"""

    def __init__(self, session_id: str, db_path: str, criar: bool = False):
        from app.services.session_store import SessionStore
        self.session_id = session_id
        self.db_path = db_path
        self.store = SessionStore(db_path, criar)
        self.sheets = DiskSheetsCache(db_path, criar, store=self.store)

    def _read_metadata(self, key: str, default: Any = None) -> Any:
        return self.store.ler_metadata(key, default)

    def _write_metadata(self, key: str, val: Any):
        self.store.gravar_metadata(key, val)

    @property
    def column_mapping(self) -> Dict[str, Dict[str, str]]:
        return self._read_metadata("column_mapping", {})

    @column_mapping.setter
    def column_mapping(self, val: Dict[str, Dict[str, str]]):
        self._write_metadata("column_mapping", val)

    @property
    def hidden_columns(self) -> Dict[str, List[str]]:
        return self._read_metadata("hidden_columns", {})

    @hidden_columns.setter
    def hidden_columns(self, val: Dict[str, List[str]]):
        self._write_metadata("hidden_columns", val)

    @property
    def connected_job_id(self) -> Optional[str]:
        return self._read_metadata("connected_job_id", None)

    @connected_job_id.setter
    def connected_job_id(self, val: Optional[str]):
        self._write_metadata("connected_job_id", val)

    @property
    def user_id(self) -> Optional[str]:
        return self._read_metadata("user_id", None)

    @user_id.setter
    def user_id(self, val: Optional[str]):
        self._write_metadata("user_id", val)

    @property
    def created_at(self) -> float:
        return self._read_metadata("created_at", time.time())

    @created_at.setter
    def created_at(self, val: float):
        self._write_metadata("created_at", val)

    @property
    def last_accessed_at(self) -> float:
        return self._read_metadata("last_accessed_at", time.time())

    @last_accessed_at.setter
    def last_accessed_at(self, val: float):
        self._write_metadata("last_accessed_at", val)

    @property
    def connected_job_info(self) -> Optional[Dict[str, Any]]:
        return self._read_metadata("connected_job_info", None)

    @connected_job_info.setter
    def connected_job_info(self, val: Optional[Dict[str, Any]]):
        self._write_metadata("connected_job_info", val)

    @property
    def retain_until(self) -> float:
        return self._read_metadata("retain_until", 0.0)

    @retain_until.setter
    def retain_until(self, val: float):
        self._write_metadata("retain_until", val)

    @property
    def dbpepmutref(self) -> Optional[pd.DataFrame]:
        return self.store.ler_dbpepmutref()

    @dbpepmutref.setter
    def dbpepmutref(self, val: Optional[pd.DataFrame]):
        self.store.gravar_dbpepmutref(val)

    def get_sheet_data(self, sheet_name: str, page: int = 1, page_size: int = 50, search: Optional[str] = None) -> Dict[str, Any]:
        """Retorna dados paginados de uma sheet com suporte a busca"""
        ocultas = self.hidden_columns.get(sheet_name, [])
        return self.store.obter_pagina_aba(sheet_name, page, page_size, ocultas, search=search)

    def sheet_summary(self, sheet_name: str) -> Optional[Dict[str, Any]]:
        """Colunas e total de linhas sem carregar a aba inteira; None se ela nao existir"""
        first_page = self.store.obter_pagina_aba(sheet_name, page=1, page_size=1)
        if "error" in first_page:
            return None
        return {"columns": first_page["all_columns"], "row_count": first_page["total_rows"]}

def detectar_colunas(sheets: Dict[str, pd.DataFrame]) -> Dict[str, Dict[str, Optional[str]]]:
    """Auto-detecta colunas chave em cada sheet"""
    resultado = {}

    for sheet_name, df in sheets.items():
        colunas_lower = {c.lower().replace(" ", "").replace("_", ""): c for c in df.columns}
        detectado = {}

        for campo_logico, aliases in COLUMN_ALIASES.items():
            match = None
            for alias in aliases:
                normalizado = alias.lower().replace(" ", "").replace("_", "")
                if normalizado in colunas_lower:
                    match = colunas_lower[normalizado]
                    break
            detectado[campo_logico] = match

        resultado[sheet_name.lower()] = detectado

    return resultado

def _caminho_sessao(session_id: Any) -> Optional[str]:
    """Retorna o caminho do SQLite da sessao ou None se o ID nao for seguro

    Aceita somente UUID canonico (minusculo, com hifens) e arquivo regular
    diretamente dentro de SESSIONS_DIR, sem symlink
    """
    if not isinstance(session_id, str):
        return None
    try:
        if str(uuid.UUID(session_id)) != session_id:
            return None
    except ValueError:
        return None

    raiz = os.path.realpath(SESSIONS_DIR)
    caminho = os.path.join(raiz, f"{session_id}.db")
    if os.path.islink(caminho):
        return None
    if os.path.dirname(os.path.realpath(caminho)) != raiz:
        return None
    if os.path.exists(caminho) and not os.path.isfile(caminho):
        return None
    return caminho


def criar_sessao(sheets: Dict[str, pd.DataFrame], user_id: Optional[str] = None) -> AnalysisSession:
    """Cria nova sessao no SQLite"""
    session_id = str(uuid.uuid4())
    db_path = _caminho_sessao(session_id)
    if db_path is None:
        raise ValueError("Invalid session path")
    session = AnalysisSession(session_id, db_path, criar=True)
    # Salva os dataframes e metadata iniciais
    for name, df in sheets.items():
        session.sheets[name] = df
    session.user_id = user_id
    session.created_at = time.time()
    session.last_accessed_at = time.time()
    return session

def _expirada_por_tempo(session: "AnalysisSession", agora: float) -> bool:
    return agora - session.last_accessed_at > SESSION_TTL and agora > session.retain_until


def sessoes_com_tarefa_ativa(session_ids: Optional[List[str]] = None) -> set:
    """IDs de sessao com AsyncTask pending ou running

    Levanta excecao se o banco nao responder, para quem chama preservar a sessao
    """
    from app.core.sync_database import SyncSessionLocal
    from app.models.async_task import AsyncTask
    with SyncSessionLocal() as db:
        query = db.query(AsyncTask.session_id).filter(AsyncTask.status.in_(("pending", "running")))
        if session_ids is not None:
            query = query.filter(AsyncTask.session_id.in_(session_ids))
        return {row[0] for row in query.distinct()}


def _tarefa_ativa(session_id: str) -> bool:
    try:
        return session_id in sessoes_com_tarefa_ativa([session_id])
    except Exception as e:
        # Sem confirmacao do banco a sessao e preservada
        logger.warning(f"Nao foi possivel consultar tarefas da sessao {session_id}: {e}")
        return True


def reter_sessao(session_id: str, segundos: float = TASK_RETENTION) -> None:
    """Estende a retencao de uma sessao existente sem recria-la"""
    db_path = _caminho_sessao(session_id)
    if db_path is None or not os.path.exists(db_path):
        return
    session = AnalysisSession(session_id, db_path)
    session.retain_until = max(session.retain_until, time.time() + segundos)


def obter_sessao(session_id: str, user_id: Optional[str] = None) -> Optional[AnalysisSession]:
    """Retorna sessao pelo ID e valida ownership se fornecido"""
    db_path = _caminho_sessao(session_id)
    if db_path is None or not os.path.exists(db_path):
        return None

    session = AnalysisSession(session_id, db_path)
    if _expirada_por_tempo(session, time.time()) and not _tarefa_ativa(session_id):
        remover_sessao(session_id)
        return None

    if session.user_id is not None and session.user_id != user_id:
        return None

    session.last_accessed_at = time.time()
    return session


def sessao_existe(session_id: str) -> bool:
    db_path = _caminho_sessao(session_id)
    return db_path is not None and os.path.exists(db_path)


def remover_sessao(session_id: str):
    """Remove sessao do disco"""
    db_path = _caminho_sessao(session_id)
    if db_path is not None and os.path.exists(db_path):
        try:
            os.remove(db_path)
        except Exception:
            pass


def limpar_sessoes_expiradas():
    """Remove sessoes expiradas do disco"""
    agora = time.time()
    if not os.path.exists(SESSIONS_DIR):
        return

    try:
        protegidas = sessoes_com_tarefa_ativa()
    except Exception as e:
        # Sem saber quais sessoes estao em uso nenhuma e removida neste ciclo
        logger.warning(f"Limpeza de sessoes adiada, tarefas ativas indisponiveis: {e}")
        return

    removidos = 0
    for filename in os.listdir(SESSIONS_DIR):
        if filename.endswith(".db"):
            session_id = filename[:-3]
            db_path = _caminho_sessao(session_id)
            if db_path is None:
                continue
            try:
                session = AnalysisSession(session_id, db_path)
                if session_id not in protegidas and _expirada_por_tempo(session, agora):
                    remover_sessao(session_id)
                    removidos += 1
            except sqlite3.OperationalError as e:
                # Bloqueio ou falha de acesso nao indica corrupcao, reavalia no proximo ciclo
                logger.warning(f"Limpeza adiada para sessao {session_id}: {e}")
            except sqlite3.DatabaseError as e:
                # Arquivo que nao e banco SQLite valido
                logger.warning(f"Sessao {session_id} corrompida removida: {e}")
                try:
                    os.remove(db_path)
                    removidos += 1
                except Exception:
                    pass
            except Exception as e:
                logger.error(f"Limpeza da sessao {session_id} falhou, arquivo preservado: {e}")

    if removidos > 0:
        logger.info(f"Limpeza: {removidos} sessoes expiradas em disco removidas")
