"""Contrato do arquivo de relacao e FASTA validos nos processadores (I04, I07)"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

import pandas as pd
from Bio import SeqIO

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.processors.missense import process_missense  # noqa: E402
from app.processors.indel import process_indel  # noqa: E402
from app.processors.stoploss import process_stoploss  # noqa: E402
from app.processors.frameshift import process_frameshift  # noqa: E402

HEADER = ["ProteinID", "SNP", "Mutation", "Position", "PeptideSequence", "ReferencePeptide"]
PROTEINA = "MAAAAAAAAAR"
# CDS: ATG AAA + 8x GCT + TAA; depois do stop, GCT GCT TAA
CDS = "ATGAAA" + "GCT" * 8 + "TAA"
TRANSCRITO = CDS + "GCTGCTTAA"


class TestRelationContract(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        (self.d / "np.fasta").write_text(f">NP_1.1 sintetica\n{PROTEINA}\n")
        (self.d / "nm.fasta").write_text(f">NM_1.1 sintetica\n{TRANSCRITO}\n")
        (self.d / "cds.tsv").write_text(f"NM\tNP\tstart\tend\nNM_1\tNP_1\t1\t{len(CDS)}\n")

    def tearDown(self):
        self.tmp.cleanup()

    def _entrada(self, linhas):
        p = self.d / "in.txt"
        p.write_text("\n".join(linhas) + "\n")
        return str(p)

    def _relacao(self, caminho):
        return pd.read_csv(caminho, sep="\t")

    def _fasta(self, caminho):
        texto = Path(caminho).read_text()
        registros = list(SeqIO.parse(caminho, "fasta"))
        return texto, registros

    def _assert_fasta_valido(self, caminho, minimo=1):
        texto, registros = self._fasta(caminho)
        self.assertGreaterEqual(len(registros), minimo)
        self.assertTrue(texto.startswith(">"))
        for r in registros:
            self.assertEqual(str(r.seq), str(r.seq).upper())
            self.assertTrue(len(r.seq) > 0)

    def test_missense_duas_variantes_duas_linhas_com_header(self):
        out = [str(self.d / n) for n in ("m.fasta", "m.tsv", "m_dbf.fasta")]
        process_missense(self._entrada(["NP_1:p.Ala5Gly\trs1", "NP_1:p.Ala6Val\trs2"]), str(self.d / "np.fasta"), *out)
        df = self._relacao(out[1])
        self.assertEqual(list(df.columns), HEADER)
        self.assertEqual(len(df), 2)
        self.assertEqual(df["ProteinID"].tolist(), ["NP_1", "NP_1"])
        self.assertEqual(df["Mutation"].tolist(), ["p.Ala5Gly", "p.Ala6Val"])
        self.assertEqual(df["Position"].tolist(), [1, 1])
        self.assertEqual(df["PeptideSequence"].tolist(), ["MAAAGAAAAAR", "MAAAAVAAAAR"])
        self.assertEqual(df["ReferencePeptide"].tolist(), [PROTEINA, PROTEINA])
        self._assert_fasta_valido(out[0], 2)
        self._assert_fasta_valido(out[2], 1)

    def test_indel_relacao_uma_linha_por_peptideo_e_fasta_valido(self):
        out = [str(self.d / n) for n in ("i.fasta", "i.tsv", "i_dbf.fasta")]
        process_indel(self._entrada(["NP_1:p.Ala5del\trs3"]), str(self.d / "np.fasta"), *out)
        df = self._relacao(out[1])
        self.assertEqual(list(df.columns), HEADER)
        self.assertEqual(len(df), 1)
        linha = df.iloc[0]
        self.assertEqual(linha["ProteinID"], "NP_1")
        self.assertEqual(linha["Mutation"], "p.Ala5del")
        self.assertEqual(linha["Position"], 1)
        self.assertEqual(linha["PeptideSequence"], "MAAAAAAAAR")
        self.assertEqual(linha["PeptideSequence"], linha["PeptideSequence"].upper())
        self._assert_fasta_valido(out[0], 1)

    def test_stoploss_relacao_e_fasta_validos(self):
        out = [str(self.d / n) for n in ("s.fasta", "s.tsv")]
        stop_pos = len(CDS) - 2  # base T do TAA
        process_stoploss(self._entrada([f"NM_1:c.{stop_pos}T>C\trs4"]), str(self.d / "nm.fasta"), str(self.d / "cds.tsv"), *out)
        df = self._relacao(out[1])
        self.assertEqual(list(df.columns), HEADER)
        self.assertEqual(len(df), 1)
        linha = df.iloc[0]
        self.assertEqual(linha["ProteinID"], "NP_1")
        self.assertEqual(linha["Mutation"], f"c.{stop_pos}T>C")
        self.assertGreaterEqual(linha["Position"], 1)
        self._assert_fasta_valido(out[0], 1)

    def test_relacao_vazia_ainda_tem_header(self):
        out = [str(self.d / n) for n in ("v.fasta", "v.tsv", "v_dbf.fasta")]
        process_missense(self._entrada(["NP_INEXISTENTE:p.Ala5Gly"]), str(self.d / "np.fasta"), *out)
        df = self._relacao(out[1])
        self.assertEqual(list(df.columns), HEADER)
        self.assertEqual(len(df), 0)

    def test_frameshift_fasta_continua_valido(self):
        # CDS a partir da base 2: CDS na base 1 e o I57, tratado em outro lote
        (self.d / "nm2.fasta").write_text(f">NM_2.1 sintetica\nC{TRANSCRITO}\n")
        (self.d / "cds2.tsv").write_text(f"NM\tNP\tstart\tend\nNM_2\tNP_2\t2\t{len(CDS) + 1}\n")
        out = [str(self.d / n) for n in ("f.fasta", "f_in.fasta", "f_ext.fasta")]
        process_frameshift(self._entrada(["NM_2:c.4del\trs5"]), str(self.d / "nm2.fasta"), str(self.d / "cds2.tsv"), *out)
        registros = sum(len(list(SeqIO.parse(p, "fasta"))) for p in out)
        self.assertGreaterEqual(registros, 1)
        for p in out:
            texto = Path(p).read_text()
            self.assertTrue(texto == "" or texto.startswith(">"))


class TestProcessorToAnalysisBridge(unittest.IsolatedAsyncioTestCase):
    """Saida real do missense alimenta load-job-session, connect-job e add-protein-id"""

    async def asyncSetUp(self):
        import io
        from unittest import mock
        from fastapi.testclient import TestClient
        from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
        from sqlalchemy.orm import sessionmaker
        from app.main import app
        from app.core.database import Base, get_db
        from app.models.user import User
        from app.models.job import Job, JobStatus
        from app.services import analysis_session
        from auth_helpers import token_com_sessao

        self.io = io
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.patch = mock.patch.object(analysis_session, "SESSIONS_DIR", str(self.d / "sessions"))
        self.patch.start()

        self.engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        factory = sessionmaker(self.engine, class_=AsyncSession, expire_on_commit=False)
        async with self.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def override_get_db():
            async with factory() as s:
                yield s

        self.app = app
        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)

        # Relacao gerada pelo processador real sobre referencia sintetica
        (self.d / "np.fasta").write_text(">NP_1.1 a\nMAAAAAAAAAR\n>NP_2.1 b\nMCCCCCCCCCK\n")
        (self.d / "in.txt").write_text("NP_1:p.Ala5Gly\trs1\nNP_2:p.Cys5Val\trs2\n")
        out = [str(self.d / n) for n in ("m.fasta", "m.tsv", "m_dbf.fasta")]
        process_missense(str(self.d / "in.txt"), str(self.d / "np.fasta"), *out)

        async with factory() as db:
            user = User(email="ponte@example.com", hashed_password="x", is_verified=True)
            db.add(user)
            await db.commit()
            await db.refresh(user)
            job = Job(user_id=user.id, mutation_type="missense", input_mode="text", status=JobStatus.COMPLETED,
                      output_fasta_path=out[0], output_dbpepmutref_path=out[1], output_dbf_path=out[2])
            db.add(job)
            await db.commit()
            await db.refresh(job)
            self.job_id = str(job.id)
        self.headers = {"Authorization": f"Bearer {await token_com_sessao(factory, user.id)}"}

    async def asyncTearDown(self):
        self.app.dependency_overrides.clear()
        self.patch.stop()
        await self.engine.dispose()
        self.tmp.cleanup()

    async def test_load_job_session_preserva_todas_as_variantes(self):
        resp = self.client.post(f"/api/v1/analysis/load-job-session/{self.job_id}", headers=self.headers)
        self.assertEqual(resp.status_code, 200, resp.text)
        corpo = resp.json()
        nome = next(iter(corpo["sheets"]))
        # Formato unico de sessao (C13): colunas e total por aba
        self.assertEqual(corpo["sheets"][nome]["row_count"], 2)
        self.assertEqual(corpo["sheets"][nome]["columns"], list(HEADER))

    async def test_add_protein_id_usa_relacao_conectada(self):
        resultados = pd.DataFrame({"Peptide": ["MAAAGAAAAAR", "MCCCVCCCCCK", "NAOEXISTE"]}).to_csv(index=False).encode()
        resp = self.client.post("/api/v1/analysis/upload", headers=self.headers,
                                files=[("files", ("busca.csv", self.io.BytesIO(resultados), "text/csv"))])
        self.assertEqual(resp.status_code, 200, resp.text)
        sid = resp.json()["session_id"]

        resp = self.client.post("/api/v1/analysis/connect-job", headers=self.headers,
                                json={"session_id": sid, "job_id": self.job_id})
        self.assertEqual(resp.status_code, 200, resp.text)

        resp = self.client.post("/api/v1/analysis/add-protein-id", headers=self.headers,
                                json={"session_id": sid, "target_sheet": "data", "target_sequence_column": "Peptide"})
        self.assertEqual(resp.status_code, 200, resp.text)
        linhas = resp.json()["data"]["data"]
        mapa = {l["Peptide"]: l["TheProteinLocci"] for l in linhas}
        self.assertEqual(mapa["MAAAGAAAAAR"], "NP_1")
        self.assertEqual(mapa["MCCCVCCCCCK"], "NP_2")
        self.assertEqual(mapa["NAOEXISTE"], "")


if __name__ == "__main__":
    unittest.main()
