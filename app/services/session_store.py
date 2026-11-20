import os
import json
import sqlite3
import uuid
from typing import Dict, List, Any, Optional
import pandas as pd

class SheetVersionConflict(Exception):
    """A aba mudou depois de lida; gravar sobrescreveria outra alteracao"""


class SessionStore:
    def __init__(self, db_path: str, criar: bool = True):
        self.db_path = db_path
        # Sem criar, sessao removida pelo GC nao e recriada vazia por uma escrita tardia
        self.criar = criar

    def obter_conexao(self):
        if self.criar:
            # garante existencia da pasta destino
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            return sqlite3.connect(self.db_path, timeout=30.0)
        return sqlite3.connect(f"file:{self.db_path}?mode=rw", uri=True, timeout=30.0)

    def ler_metadata(self, key: str, default: Any = None) -> Any:
        conexao = self.obter_conexao()
        try:
            cursor = conexao.cursor()
            if self.criar:
                cursor.execute("CREATE TABLE IF NOT EXISTS _metadata (key TEXT PRIMARY KEY, val TEXT)")
                conexao.commit()
            try:
                cursor.execute("SELECT val FROM _metadata WHERE key=?", (key,))
            except sqlite3.OperationalError:
                return default
            linha = cursor.fetchone()
            if linha:
                return json.loads(linha[0])
            return default
        finally:
            conexao.close()

    def gravar_metadata(self, key: str, val: Any):
        conexao = self.obter_conexao()
        try:
            cursor = conexao.cursor()
            cursor.execute("CREATE TABLE IF NOT EXISTS _metadata (key TEXT PRIMARY KEY, val TEXT)")
            cursor.execute("INSERT OR REPLACE INTO _metadata (key, val) VALUES (?, ?)", (key, json.dumps(val)))
            conexao.commit()
        finally:
            conexao.close()

    def obter_mapeamento(self) -> Dict[str, Any]:
        return self.ler_metadata("sheet_mapping", {"original_to_safe": {}})

    @staticmethod
    def _mapeamento_em(cursor) -> Dict[str, Any]:
        # Le o mapeamento na mesma conexao da operacao em curso
        cursor.execute("CREATE TABLE IF NOT EXISTS _metadata (key TEXT PRIMARY KEY, val TEXT)")
        cursor.execute("SELECT val FROM _metadata WHERE key='sheet_mapping'")
        linha = cursor.fetchone()
        return json.loads(linha[0]) if linha else {"original_to_safe": {}}

    def versao_aba(self, original_name: str) -> Optional[int]:
        info = self.obter_mapeamento()["original_to_safe"].get(original_name.lower())
        return info.get("version", 0) if info else None

    def escrever_aba(
        self, original_name: str, df: pd.DataFrame, versao_esperada: Optional[int] = None, somente_nova: bool = False
    ) -> int:
        """Grava a aba inteira e devolve a nova versao

        Com versao_esperada a gravacao so acontece se a aba ainda estiver nela.
        Com somente_nova so acontece se a aba ainda nao existir.
        Tabela e mapeamento trocam na mesma transacao
        """
        chave = original_name.lower()
        temporaria = f"_tmp_{uuid.uuid4().hex}"
        conexao = self.obter_conexao()
        try:
            # Dados vao para tabela temporaria antes de qualquer trava
            colunas_temp = {col: f"tmp_{i}" for i, col in enumerate(df.columns)}
            df.rename(columns=colunas_temp).to_sql(temporaria, conexao, if_exists="replace", index=False)

            conexao.isolation_level = None
            cursor = conexao.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                mapeamento = self._mapeamento_em(cursor)
                atual = mapeamento["original_to_safe"].get(chave)
                versao_atual = atual.get("version", 0) if atual else None
                if somente_nova and atual:
                    raise SheetVersionConflict(f"Sheet '{original_name}' already exists")
                if versao_esperada is not None and versao_esperada != versao_atual:
                    raise SheetVersionConflict(
                        f"Sheet '{original_name}' changed during the operation (version {versao_atual}, expected {versao_esperada})"
                    )
                if atual:
                    tabela_segura = atual["safe_table"]
                    mapa_antigo = atual["columns"]
                else:
                    # Proximo indice livre, sem reaproveitar tabela de aba existente apos exclusao
                    usados = [
                        int(info["safe_table"].split("_")[1])
                        for info in mapeamento["original_to_safe"].values()
                    ]
                    tabela_segura = f"sheet_{max(usados) + 1 if usados else 0}"
                    mapa_antigo = {}
                # Mapa reflete somente as colunas atuais, mantendo o nome interno das que permanecem
                mapa_colunas = {col: mapa_antigo[col] for col in df.columns if col in mapa_antigo}
                proximo = max((int(v.split("_")[1]) for v in mapa_colunas.values()), default=-1) + 1
                for col in df.columns:
                    if col not in mapa_colunas:
                        mapa_colunas[col] = f"col_{proximo}"
                        proximo += 1
                # Temporaria recebe os nomes internos definitivos e substitui a tabela da aba
                for col in df.columns:
                    cursor.execute(f'ALTER TABLE "{temporaria}" RENAME COLUMN "{colunas_temp[col]}" TO "{mapa_colunas[col]}"')
                cursor.execute(f'DROP TABLE IF EXISTS "{tabela_segura}"')
                cursor.execute(f'ALTER TABLE "{temporaria}" RENAME TO "{tabela_segura}"')
                nova_versao = (versao_atual or 0) + 1
                mapeamento["original_to_safe"][chave] = {
                    "original_name": original_name,
                    "safe_table": tabela_segura,
                    "columns": mapa_colunas,
                    "version": nova_versao,
                }
                cursor.execute(
                    "INSERT OR REPLACE INTO _metadata (key, val) VALUES ('sheet_mapping', ?)",
                    (json.dumps(mapeamento),),
                )
                cursor.execute("COMMIT")
                return nova_versao
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
        finally:
            try:
                conexao.execute(f'DROP TABLE IF EXISTS "{temporaria}"')
            except sqlite3.Error:
                pass
            conexao.close()

    def ler_aba_versionada(self, original_name: str) -> tuple:
        """Le a aba e a versao numa unica leitura consistente; (None, None) se nao existir"""
        chave = original_name.lower()
        conexao = self.obter_conexao()
        try:
            conexao.isolation_level = None
            cursor = conexao.cursor()
            cursor.execute("BEGIN")
            try:
                mapeamento = self._mapeamento_em(cursor)
                if chave not in mapeamento["original_to_safe"]:
                    return None, None
                info = mapeamento["original_to_safe"][chave]
                df_renomeado = pd.read_sql_query(f'SELECT * FROM "{info["safe_table"]}"', conexao)
            finally:
                cursor.execute("COMMIT")
        finally:
            conexao.close()
        mapa_reverso = {v: k for k, v in info["columns"].items()}
        df = df_renomeado.rename(columns=mapa_reverso)
        return df, info.get("version", 0)

    def ler_aba(self, original_name: str) -> Optional[pd.DataFrame]:
        return self.ler_aba_versionada(original_name)[0]

    def deletar_aba(self, original_name: str):
        chave = original_name.lower()
        conexao = self.obter_conexao()
        try:
            conexao.isolation_level = None
            cursor = conexao.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                mapeamento = self._mapeamento_em(cursor)
                info = mapeamento["original_to_safe"].pop(chave, None)
                if info is not None:
                    cursor.execute(f'DROP TABLE IF EXISTS "{info["safe_table"]}"')
                    cursor.execute(
                        "INSERT OR REPLACE INTO _metadata (key, val) VALUES ('sheet_mapping', ?)",
                        (json.dumps(mapeamento),),
                    )
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
        finally:
            conexao.close()

    def listar_abas(self) -> List[str]:
        mapeamento = self.obter_mapeamento()
        return [info["original_name"] for info in mapeamento["original_to_safe"].values()]

    def obter_pagina_aba(
        self,
        original_name: str,
        page: int = 1,
        page_size: int = 50,
        colunas_ocultas: List[str] = None,
        search: Optional[str] = None
    ) -> Dict[str, Any]:
        if colunas_ocultas is None:
            colunas_ocultas = []
        chave = original_name.lower()
        conexao = self.obter_conexao()
        in_tx = False
        try:
            conexao.isolation_level = None
            conexao.execute("BEGIN")
            in_tx = True
            mapeamento = self._mapeamento_em(conexao.cursor())
            if chave not in mapeamento["original_to_safe"]:
                return {"error": f"Sheet '{original_name}' not found"}
            return self._pagina(conexao, original_name, mapeamento, page, page_size, colunas_ocultas, search)
        finally:
            if in_tx:
                try:
                    conexao.execute("COMMIT")
                except sqlite3.Error:
                    pass
            conexao.close()

    def _pagina(self, conexao, original_name, mapeamento, page, page_size, colunas_ocultas, search) -> Dict[str, Any]:
        chave = original_name.lower()
        info = mapeamento["original_to_safe"][chave]
        tabela_segura = info["safe_table"]
        mapa_colunas = info["columns"]
        todas_colunas = list(mapa_colunas.keys())
        colunas_visiveis = [c for c in todas_colunas if c not in colunas_ocultas]

        where_clause = ""
        where_params = []
        if search and colunas_visiveis:
            # Busca literal: % e _ digitados pelo usuario nao viram curinga
            term = search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clausulas = [f'CAST("{mapa_colunas[c]}" AS TEXT) LIKE ? ESCAPE \'\\\'' for c in colunas_visiveis]
            where_clause = f" WHERE ({' OR '.join(clausulas)})"
            where_params = [f"%{term}%"] * len(colunas_visiveis)

        cursor = conexao.cursor()
        cursor.execute(f'SELECT count(*) FROM "{tabela_segura}"{where_clause}', where_params)
        total_linhas = cursor.fetchone()[0]
        total_paginas = max(1, (total_linhas + page_size - 1) // page_size) if total_linhas > 0 else 1
        page = max(1, min(page, total_paginas))
        offset = (page - 1) * page_size
        if not colunas_visiveis:
            return {
                "sheet_name": info["original_name"],
                "columns": [],
                "all_columns": todas_colunas,
                "data": [],
                "total_rows": total_linhas,
                "page": page,
                "page_size": page_size,
                "total_pages": total_paginas,
            }
        partes_select = []
        for col in colunas_visiveis:
            col_segura = mapa_colunas[col]
            alias_escapado = col.replace('"', '""')
            partes_select.append(f'"{col_segura}" AS "{alias_escapado}"')
        query_select = ", ".join(partes_select)
        query = f'SELECT {query_select} FROM "{tabela_segura}"{where_clause} LIMIT ? OFFSET ?'
        params = where_params + [page_size, offset]
        cursor.execute(query, params)
        nomes_colunas = [desc[0] for desc in cursor.description]
        data = []
        for linha in cursor.fetchall():
            data.append(dict(zip(nomes_colunas, linha)))
        for registro in data:
            for k, v in registro.items():
                if v is None:
                    registro[k] = ""
        return {
            "sheet_name": info["original_name"],
            "columns": colunas_visiveis,
            "all_columns": todas_colunas,
            "data": data,
            "total_rows": total_linhas,
            "page": page,
            "page_size": page_size,
            "total_pages": total_paginas,
        }

    def ler_dbpepmutref(self) -> Optional[pd.DataFrame]:
        conexao = self.obter_conexao()
        try:
            cursor = conexao.cursor()
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='_dbpepmutref'")
            if not cursor.fetchone():
                return None
            return pd.read_sql_query("SELECT * FROM _dbpepmutref", conexao)
        finally:
            conexao.close()

    def gravar_dbpepmutref(self, val: Optional[pd.DataFrame]):
        conexao = self.obter_conexao()
        try:
            if val is None:
                conexao.execute("DROP TABLE IF EXISTS _dbpepmutref")
                conexao.commit()
            else:
                val.to_sql("_dbpepmutref", conexao, if_exists="replace", index=False)
        finally:
            conexao.close()
