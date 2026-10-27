"""Contratos REST do C13: ZIP (I12), desconexao (I13), formato de sessao (I14), formatos (I30),
saidas por mutacao e resumo (I52) e contaminante como regex validada (I65)"""
import io
import json
import os
import sys
import tempfile
import unittest
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pandas as pd
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth.security import create_access_token, hash_token  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.models.session import Session  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.services import analysis_session  # noqa: E402
from app.services.job_summary import gravar_resumo  # noqa: E402
from app.worker import job_runner  # noqa: E402

RELACAO = "ProteinID\tSNP\tMutation\tPosition\tPeptideSequence\tReferencePeptide\nNP_1\trs1\tA2V\t2\tMVK\tMAK\n"


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.d / "sessions"))
        self.patch.start()
        self.client = TestClient(app)
        with SyncSessionLocal() as db:
            user = User(email=f"{uuid.uuid4().hex}@example.com", hashed_password="x", is_verified=True)
            db.add(user)
            db.commit()
            self.uid = user.id
            sid = uuid.uuid4()
            token = create_access_token({"sub": str(self.uid), "sid": str(sid)})
            db.add(Session(id=sid, token_hash=hash_token(token), user_id=self.uid,
                           expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
            db.commit()
        self.h = {"Authorization": f"Bearer {token}"}

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def _job(self, tipo, saidas, resumo=None):
        jid = uuid.uuid4()
        base = self.d / "outputs" / str(jid)
        base.parent.mkdir(parents=True, exist_ok=True)
        caminhos = {}
        for campo, sufixo in saidas.items():
            caminho = f"{base}_{sufixo}"
            Path(caminho).write_text(RELACAO if campo == "output_dbpepmutref_path" else ">p\nMVK\n")
            caminhos[campo] = caminho
        if "output_fasta_path" not in caminhos:
            caminhos["output_fasta_path"] = f"{base}_output.fasta"
        if resumo:
            gravar_resumo(f"{base}_summary.json", resumo)
        with SyncSessionLocal() as db:
            db.add(Job(id=jid, user_id=self.uid, mutation_type=MutationType(tipo), input_mode="text",
                       status=JobStatus.COMPLETED, **caminhos))
            db.commit()
        return str(jid)


class TestSaidasDoJob(_Base):
    def test_zip_autenticado_baixa_saidas_e_resumo(self):
        jid = self._job("missense", {"output_fasta_path": "output.fasta", "output_dbpepmutref_path": "relation.tsv"},
                        resumo={"aceitas": 1, "rejeitadas": [("NP_9:p.A1V", "proteina ausente")]})
        resp = self.client.get(f"/api/v1/jobs/{jid}/outputs/zip", headers=self.h)
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(resp.headers["content-type"], "application/zip")
        nomes = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
        self.assertIn(f"{jid}_relation.tsv", nomes)
        self.assertIn(f"{jid}_summary.json", nomes)

    def test_frameshift_lista_inframe_e_ext(self):
        jid = self._job("frameshift", {"output_fasta_path": "frameshift.fasta", "output_inframe_path": "inframe.fasta",
                                       "output_ext_path": "ext.fasta"})
        corpo = self.client.get(f"/api/v1/jobs/{jid}/outputs", headers=self.h).json()
        self.assertEqual([o["type"] for o in corpo["outputs"]], ["fasta", "inframe", "ext"])
        self.assertTrue(all(o["available"] for o in corpo["outputs"]))
        self.assertEqual(self.client.get(f"/api/v1/jobs/{jid}/outputs/inframe", headers=self.h).status_code, 200)

    def test_saida_ausente_e_resumo_com_rejeicoes(self):
        jid = self._job("missense", {"output_fasta_path": "output.fasta", "output_dbpepmutref_path": "relation.tsv"},
                        resumo={"aceitas": 3, "rejeitadas": [("NP_9:p.A1V", "proteina NP_9 ausente na referencia")]})
        corpo = self.client.get(f"/api/v1/jobs/{jid}/outputs", headers=self.h).json()
        self.assertEqual({o["type"]: o["available"] for o in corpo["outputs"]},
                         {"relation": True, "fasta": True, "dbf": False})
        self.assertEqual(corpo["summary"]["accepted"], 3)
        self.assertEqual(corpo["summary"]["rejected"], 1)
        self.assertEqual(corpo["summary"]["rejected_lines"][0]["line"], "NP_9:p.A1V")

    def test_worker_grava_resumo_do_processador(self):
        storage = self.d / "storage"
        jid = uuid.uuid4()
        with SyncSessionLocal() as db:
            db.add(Job(id=jid, user_id=self.uid, mutation_type=MutationType.missense, input_mode="text",
                       input_text="NP_1:p.A2V", status=JobStatus.PROCESSING, attempts=1))
            db.commit()

        def falso_missense(entrada, ref, fasta, tsv, dbf):
            Path(fasta).write_text(">p\nMVK\n")
            Path(tsv).write_text(RELACAO)
            return {"aceitas": 1, "rejeitadas": [("NP_9:p.A1V", "proteina ausente")]}

        with mock.patch.dict(os.environ, {"TEST_STORAGE_PATH": str(storage)}), \
                mock.patch.object(job_runner, "process_missense", side_effect=falso_missense):
            job_runner.run_job_by_id(str(jid), attempt=1)
        corpo = self.client.get(f"/api/v1/jobs/{jid}/outputs", headers=self.h).json()
        self.assertEqual(corpo["summary"]["rejected"], 1)


class TestFormatosAceitos(_Base):
    def _criar(self, nome, conteudo=b"NP_1:p.A2V\n", modo="file"):
        return self.client.post("/api/v1/jobs/", headers=self.h,
                                data={"mutation_type": "missense", "input_mode": modo},
                                files={"file": (nome, io.BytesIO(conteudo), "application/octet-stream")})

    def test_processor_aceita_texto_e_rejeita_planilha_e_fasta(self):
        with mock.patch.dict(os.environ, {"TEST_STORAGE_PATH": str(self.d / "storage")}):
            self.assertEqual(self._criar("in.tsv").status_code, 201)
            self.assertEqual(self._criar("in.xlsx").status_code, 400)
            self.assertEqual(self._criar("in.fasta").status_code, 400)

    def test_input_mode_invalido_rejeitado_antes_da_fila(self):
        resp = self.client.post("/api/v1/jobs/", headers=self.h,
                                data={"mutation_type": "missense", "input_mode": "outro", "input_text": "x"})
        self.assertEqual(resp.status_code, 400)

    def test_visitante_rejeita_planilha(self):
        resp = self.client.post("/api/v1/jobs/guest", data={"mutation_type": "missense", "input_mode": "file"},
                                files={"file": ("in.xlsx", io.BytesIO(b"PK"), "application/octet-stream")})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Unsupported file type", resp.json()["detail"])

    def test_analysis_rejeita_xls_com_mensagem_clara(self):
        resp = self.client.post("/api/v1/analysis/upload",
                                files=[("files", ("velho.xls", io.BytesIO(b"x"), "application/vnd.ms-excel"))])
        self.assertEqual(resp.status_code, 400)
        self.assertIn(".xlsx or .csv", resp.json()["detail"])


class TestSessaoEConexao(_Base):
    def test_carregar_job_tem_formato_de_sessao_e_conexao(self):
        jid = self._job("missense", {"output_fasta_path": "output.fasta", "output_dbpepmutref_path": "relation.tsv"})
        corpo = self.client.post(f"/api/v1/analysis/load-job-session/{jid}", headers=self.h).json()
        self.assertEqual(corpo["sheets"], {"missense_peptides": {
            "columns": ["ProteinID", "SNP", "Mutation", "Position", "PeptideSequence", "ReferencePeptide"],
            "row_count": 1}})
        self.assertEqual(corpo["connected_job_id"], jid)
        self.assertEqual(corpo["connected_job_info"], {"mutation_type": "missense", "dbpepmutref_rows": 1})
        reaberta = self.client.get(f"/api/v1/analysis/session/{corpo['session_id']}", headers=self.h).json()
        self.assertEqual(reaberta["connected_job_info"], corpo["connected_job_info"])
        self.assertEqual(reaberta["sheets"], corpo["sheets"])

    def test_desconectar_com_corpo_minimo(self):
        jid = self._job("missense", {"output_fasta_path": "output.fasta", "output_dbpepmutref_path": "relation.tsv"})
        sid = self.client.post(f"/api/v1/analysis/load-job-session/{jid}", headers=self.h).json()["session_id"]
        resp = self.client.post("/api/v1/analysis/disconnect-job", headers=self.h, json={"session_id": sid})
        self.assertEqual(resp.status_code, 200, resp.text)
        sessao = analysis_session.obter_sessao(sid, str(self.uid))
        self.assertIsNone(sessao.connected_job_id)
        self.assertIsNone(sessao.dbpepmutref)
        self.assertIsNone(sessao.connected_job_info)

    def test_pagina_identifica_a_aba(self):
        sessao = analysis_session.criar_sessao({"Dados": pd.DataFrame({"x": [1]})})
        corpo = self.client.get(f"/api/v1/analysis/sheet/{sessao.session_id}/Dados").json()
        self.assertEqual(corpo["sheet_name"], "Dados")


class TestRemocaoDestrutiva(_Base):
    def setUp(self):
        super().setUp()
        self.sessao = analysis_session.criar_sessao({"t": pd.DataFrame({"p": ["a.b", "axb", "keep", "CONT_1"], "v": [1, 2, 3, 4]})})

    def _remover(self, padrao, dry_run=False):
        return self.client.post("/api/v1/analysis/remove-contaminants", json={
            "session_id": self.sessao.session_id, "sheet_name": "t", "target_column": "p",
            "keyword": padrao, "dry_run": dry_run})

    def _linhas(self):
        return analysis_session.obter_sessao(self.sessao.session_id).sheets["t"]["p"].tolist()

    def test_regex_invalida_responde_400(self):
        resp = self._remover("[")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Invalid regular expression", resp.json()["detail"])
        self.assertEqual(len(self._linhas()), 4)

    def test_padrao_longo_demais_responde_400(self):
        self.assertEqual(self._remover("a" * 201).status_code, 400)

    def test_previa_nao_altera_a_aba(self):
        corpo = self._remover("^cont_", dry_run=True).json()
        self.assertEqual((corpo["removed_count"], corpo["remaining_count"]), (1, 3))
        self.assertEqual(corpo["sample_removed"], ["CONT_1"])
        self.assertEqual(len(self._linhas()), 4)

    def test_regex_aplicada_sem_diferenciar_maiusculas(self):
        corpo = self._remover("^cont_").json()
        self.assertEqual(corpo["removed_count"], 1)
        self.assertEqual(self._linhas(), ["a.b", "axb", "keep"])

    def test_previa_do_filtro_numerico(self):
        corpo = self.client.post("/api/v1/analysis/filter-numeric", json={
            "session_id": self.sessao.session_id, "sheet_name": "t", "target_column": "v",
            "operator": ">", "threshold": 2, "dry_run": True}).json()
        self.assertEqual((corpo["removed_count"], corpo["remaining_count"]), (2, 2))
        self.assertEqual(len(self._linhas()), 4)


if __name__ == "__main__":
    unittest.main()
