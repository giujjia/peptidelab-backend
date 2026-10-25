"""Confinamento de caminhos de sessao (I01) e do cleanup de Jobs (I61)"""
import os
import sys
import tempfile
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import pandas as pd

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.services import analysis_session  # noqa: E402
from app.services.job_cleanup import JobCleanupService  # noqa: E402


def _make_job(**paths):
    fields = {
        "output_fasta_path": None,
        "output_dbf_path": None,
        "output_dbpepmutref_path": None,
        "output_inframe_path": None,
        "output_ext_path": None,
        "file_url": None,
    }
    fields.update(paths)
    return SimpleNamespace(**fields)


class TestSessionPathConfinement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sessions = root / "sessions"
        self.sessions.mkdir()
        # Banco sintetico fora da pasta de sessoes
        self.outside = root / "outside.db"
        self.outside.write_bytes(b"sentinela")
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.sessions))
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_traversal_nao_abre_arquivo_externo(self):
        self.assertIsNone(analysis_session.obter_sessao("../outside"))
        self.assertEqual(self.outside.read_bytes(), b"sentinela")

    def test_traversal_nao_remove_arquivo_externo(self):
        analysis_session.remover_sessao("../outside")
        self.assertTrue(self.outside.exists())

    def test_ids_nao_canonicos_rejeitados(self):
        valido = str(uuid.uuid4())
        for candidato in [
            valido.upper(),
            valido.replace("-", ""),
            "{" + valido + "}",
            f" {valido}",
            "abc",
            "",
            "../" + valido,
            valido + "/../x",
        ]:
            with self.subTest(candidato=candidato):
                self.assertIsNone(analysis_session.obter_sessao(candidato))

    def test_ciclo_normal_preservado(self):
        session = analysis_session.criar_sessao({"aba": pd.DataFrame({"x": [1, 2]})}, user_id="u1")
        self.assertTrue((self.sessions / f"{session.session_id}.db").exists())
        aberta = analysis_session.obter_sessao(session.session_id, user_id="u1")
        self.assertIsNotNone(aberta)
        self.assertIsNone(analysis_session.obter_sessao(session.session_id, user_id="u2"))
        analysis_session.remover_sessao(session.session_id)
        self.assertFalse((self.sessions / f"{session.session_id}.db").exists())

    def test_limpeza_ignora_nomes_nao_canonicos(self):
        estranho = self.sessions / "nao-e-uuid.db"
        estranho.write_bytes(b"x")
        analysis_session.limpar_sessoes_expiradas()
        self.assertTrue(estranho.exists())

    def test_symlink_na_pasta_de_sessoes_rejeitado(self):
        sid = str(uuid.uuid4())
        (self.sessions / f"{sid}.db").symlink_to(self.outside)
        self.assertIsNone(analysis_session.obter_sessao(sid))
        analysis_session.remover_sessao(sid)
        self.assertTrue(self.outside.exists())


class TestSessionRoutesRejectTraversal(unittest.TestCase):
    """Rotas reais com session_id no corpo JSON nao alcancam arquivo externo"""

    def setUp(self):
        from fastapi.testclient import TestClient
        from app.main import app

        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.sessions = root / "sessions"
        self.sessions.mkdir()
        self.outside = root / "outside.db"
        self.outside.write_bytes(b"sentinela")
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.sessions))
        self.patch.start()
        self.client = TestClient(app)

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_rotas_json_retornam_404_e_preservam_sentinela(self):
        chamadas = [
            ("/api/v1/analysis/confirm-mapping", {"session_id": "../outside", "mapping": {}}),
            ("/api/v1/analysis/toggle-columns", {"session_id": "../outside", "sheet_name": "x", "hidden_columns": []}),
            ("/api/v1/analysis/connect-job", {"session_id": "../outside", "job_id": str(uuid.uuid4())}),
        ]
        for rota, corpo in chamadas:
            with self.subTest(rota=rota):
                resp = self.client.post(rota, json=corpo)
                self.assertIn(resp.status_code, (401, 404))
        resp = self.client.delete("/api/v1/analysis/session/..%2Foutside")
        self.assertIn(resp.status_code, (404, 405))
        self.assertEqual(self.outside.read_bytes(), b"sentinela")
        self.assertEqual(list(self.sessions.iterdir()), [])


class TestJobCleanupConfinement(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.base = self.root / "r" / "s" / "base"
        self.base.mkdir(parents=True)
        self.second_root = self.root / "approved"
        self.second_root.mkdir()
        self.cwd = self.root / "x" / "y"
        self.cwd.mkdir(parents=True)
        self.old_cwd = os.getcwd()
        os.chdir(self.cwd)
        self.env = mock.patch.dict(os.environ, {"TEST_STORAGE_PATH": str(self.second_root)})
        self.env.start()
        self.service = JobCleanupService(self.base)

    def tearDown(self):
        self.env.stop()
        os.chdir(self.old_cwd)
        self.tmp.cleanup()

    def test_relativo_com_parent_nao_remove_outro_arquivo(self):
        # Validacao antiga resolvia pelo cwd e removia a partir da base: arquivos diferentes
        aprovado = self.second_root / "victim.txt"
        aprovado.write_text("autorizado")
        fora = self.root / "r" / "approved" / "victim.txt"
        fora.parent.mkdir(parents=True)
        fora.write_text("fora das raizes")

        result = self.service.delete_job_files(_make_job(output_fasta_path="../../approved/victim.txt"))

        self.assertTrue(fora.exists())
        self.assertTrue(aprovado.exists())
        self.assertEqual(result.removed, [])
        self.assertIn("../../approved/victim.txt", result.security_violations)

    def test_relativo_dentro_da_base_independe_do_cwd(self):
        alvo = self.base / "outputs" / "a.fasta"
        alvo.parent.mkdir()
        alvo.write_text(">x\nAAA\n")
        result = self.service.delete_job_files(_make_job(output_fasta_path="outputs/a.fasta"))
        self.assertFalse(alvo.exists())
        self.assertEqual(result.removed, ["outputs/a.fasta"])

    def test_absoluto_dentro_da_base_removido(self):
        alvo = self.base / "outputs" / "b.fasta"
        alvo.parent.mkdir()
        alvo.write_text("x")
        result = self.service.delete_job_files(_make_job(output_dbf_path=str(alvo)))
        self.assertFalse(alvo.exists())
        self.assertTrue(result.is_success)

    def test_absoluto_fora_das_raizes_rejeitado(self):
        fora = self.root / "externo.txt"
        fora.write_text("x")
        result = self.service.delete_job_files(_make_job(output_dbf_path=str(fora)))
        self.assertTrue(fora.exists())
        self.assertFalse(result.is_success)

    def test_alias_externo_por_symlink_rejeitado(self):
        dentro = self.base / "dentro.txt"
        dentro.write_text("x")
        alias_dir = self.root / "alias"
        alias_dir.symlink_to(self.base, target_is_directory=True)
        result = self.service.delete_job_files(_make_job(output_dbf_path=str(alias_dir / "dentro.txt")))
        self.assertTrue(dentro.exists())
        self.assertFalse(result.is_success)


if __name__ == "__main__":
    unittest.main()
