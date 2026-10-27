"""Retencao e manutencao: exclusao de Job ativo e expurgos seguros (I24), dados de conta e registros vencidos (I31),
upload sem Job (I51), workspace do exemplo (I53) e marco de falha (I62)"""
import io
import os
import sys
import tempfile
import unittest
import uuid
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth.security import create_access_token, hash_token  # noqa: E402
from app.core.database import get_db  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.models.email_log import EmailLog  # noqa: E402
from app.models.email_rate_limit import EmailRateLimit  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.models.session import Session  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.job import MutationType  # noqa: E402
from app.services.email_usage_service import gerar_hash_email  # noqa: E402
from app.worker import maintenance, run_worker  # noqa: E402

STORAGE = Path(os.environ["TEST_STORAGE_PATH"])
OUTPUTS = STORAGE / "outputs"
AGORA = datetime.now(timezone.utc)


def _limpar():
    with SyncSessionLocal() as db:
        for model in (AsyncTask, EmailLog, EmailRateLimit, Session, Job, User):
            db.query(model).delete()
        db.commit()


def _usuario(email=None, deleted_at=None):
    with SyncSessionLocal() as db:
        u = User(email=email or f"{uuid.uuid4().hex}@example.com", hashed_password="x", is_verified=True,
                 deleted_at=deleted_at, active_status=deleted_at is None)
        db.add(u)
        db.commit()
        return u.id, u.email


def _token(uid):
    sid = uuid.uuid4()
    token = create_access_token({"sub": str(uid), "sid": str(sid)})
    with SyncSessionLocal() as db:
        db.add(Session(id=sid, token_hash=hash_token(token), user_id=uid, expires_at=AGORA + timedelta(days=1)))
        db.commit()
    return {"Authorization": f"Bearer {token}"}


def _job(uid, status, criado=None, finalizado=None, atualizado=None, saidas=("output.fasta",)):
    jid = uuid.uuid4()
    OUTPUTS.mkdir(parents=True, exist_ok=True)
    caminhos = []
    for sufixo in saidas:
        caminho = OUTPUTS / f"{jid}_{sufixo}"
        caminho.write_text("x")
        caminhos.append(str(caminho))
    with SyncSessionLocal() as db:
        db.add(Job(id=jid, user_id=uid, mutation_type=MutationType.missense, input_mode="text", status=status,
                   output_fasta_path=caminhos[0] if caminhos else None, created_at=criado or AGORA,
                   finished_at=finalizado, updated_at=atualizado or finalizado or criado or AGORA))
        db.commit()
    return jid, caminhos


def _existe_job(jid):
    with SyncSessionLocal() as db:
        return db.get(Job, jid) is not None


class _Base(unittest.TestCase):
    def setUp(self):
        _limpar()
        self.client = TestClient(app)


class TestExclusaoDeJob(_Base):
    def test_job_em_execucao_nao_e_excluido(self):
        uid, _ = _usuario()
        jid, caminhos = _job(uid, JobStatus.PROCESSING)
        resp = self.client.delete(f"/api/v1/jobs/{jid}", headers=_token(uid))
        self.assertEqual(resp.status_code, 409)
        self.assertTrue(_existe_job(jid))
        self.assertTrue(os.path.exists(caminhos[0]))

    def test_job_pendente_sai_antes_que_o_worker_o_reivindique(self):
        uid, _ = _usuario()
        jid, _ = _job(uid, JobStatus.PENDING, saidas=())
        self.assertEqual(self.client.delete(f"/api/v1/jobs/{jid}", headers=_token(uid)).status_code, 200)
        self.assertFalse(_existe_job(jid))
        with SyncSessionLocal() as db:
            self.assertIsNone(run_worker.claim_next(db, "job"))

    def test_exclusao_remove_saidas_parciais_fora_dos_campos(self):
        uid, _ = _usuario()
        jid, caminhos = _job(uid, JobStatus.FAILED, saidas=("output.fasta", "relation.tsv", "summary.json"))
        self.assertEqual(self.client.delete(f"/api/v1/jobs/{jid}", headers=_token(uid)).status_code, 200)
        self.assertFalse([c for c in caminhos if os.path.exists(c)])


class TestExpurgos(_Base):
    def setUp(self):
        super().setUp()
        # Arquivo fora das raizes permitidas, criado pelo proprio teste
        self.tmp = tempfile.TemporaryDirectory(prefix="fora_do_storage_")
        self.fora = os.path.join(self.tmp.name, "nao_apagar.txt")
        Path(self.fora).write_text("x")

    def tearDown(self):
        self.tmp.cleanup()

    def test_falha_recente_de_job_antigo_nao_e_expurgada(self):
        uid, _ = _usuario()
        recente, _ = _job(uid, JobStatus.FAILED, criado=AGORA - timedelta(days=20), finalizado=AGORA)
        antigo, caminhos = _job(uid, JobStatus.FAILED, criado=AGORA - timedelta(days=20), finalizado=AGORA - timedelta(days=8))
        legado, _ = _job(uid, JobStatus.FAILED, criado=AGORA - timedelta(days=20), atualizado=AGORA - timedelta(days=1))
        maintenance.run_purge_failed_jobs(days=7)
        self.assertTrue(_existe_job(recente))
        self.assertFalse(_existe_job(antigo))
        self.assertFalse(os.path.exists(caminhos[0]))
        self.assertTrue(_existe_job(legado))

    def test_expurgo_preserva_job_cujo_arquivo_nao_pode_sair(self):
        uid, _ = _usuario()
        jid, _ = _job(uid, JobStatus.FAILED, criado=AGORA - timedelta(days=30), finalizado=AGORA - timedelta(days=30))
        with SyncSessionLocal() as db:
            db.get(Job, jid).file_url = self.fora
            db.commit()
        maintenance.run_purge_failed_jobs(days=7)
        self.assertTrue(_existe_job(jid))
        self.assertTrue(os.path.exists(self.fora))

    def test_expurgo_por_idade_nao_toca_job_ativo(self):
        uid, _ = _usuario()
        ativo, _ = _job(uid, JobStatus.PENDING, criado=AGORA - timedelta(days=90))
        maintenance.run_purge_old_jobs(days=60)
        self.assertTrue(_existe_job(ativo))

    def test_conta_expurgada_leva_tarefas_e_registros_de_email(self):
        uid, email = _usuario(deleted_at=AGORA - timedelta(days=61))
        _job(uid, JobStatus.COMPLETED)
        h = gerar_hash_email(email)
        with SyncSessionLocal() as db:
            db.add(AsyncTask(id=str(uuid.uuid4()), task_type="esm", session_id="s", user_id=str(uid), status="done",
                             payload=f'{{"user_email": "{email}"}}'))
            db.add(EmailLog(masked_email="x", recipient_hash=h, reason="register", status="sent", provider="resend"))
            db.add(EmailRateLimit(key=f"email_daily:{h}", last_sent_at=AGORA, count=1, expires_at=AGORA + timedelta(hours=1)))
            db.commit()
        maintenance.run_purge_deleted_accounts()
        with SyncSessionLocal() as db:
            self.assertIsNone(db.get(User, uid))
            self.assertEqual(db.query(AsyncTask).filter(AsyncTask.user_id == str(uid)).count(), 0)
            self.assertEqual(db.query(EmailLog).filter(EmailLog.recipient_hash == h).count(), 0)
            self.assertEqual(db.query(EmailRateLimit).count(), 0)

    def test_conta_com_arquivo_que_nao_sai_fica_para_a_proxima_rodada(self):
        uid, _ = _usuario(deleted_at=AGORA - timedelta(days=61))
        jid, _ = _job(uid, JobStatus.COMPLETED)
        with SyncSessionLocal() as db:
            db.get(Job, jid).file_url = self.fora
            db.commit()
        maintenance.run_purge_deleted_accounts()
        with SyncSessionLocal() as db:
            self.assertIsNotNone(db.get(User, uid))
        self.assertTrue(_existe_job(jid))

    def test_registros_vencidos_saem_e_ativos_ficam(self):
        uid, _ = _usuario()
        with SyncSessionLocal() as db:
            db.add(Session(id=uuid.uuid4(), token_hash="a", user_id=uid, expires_at=AGORA - timedelta(days=10)))
            viva = uuid.uuid4()
            db.add(Session(id=viva, token_hash="b", user_id=uid, expires_at=AGORA + timedelta(days=1)))
            db.add(EmailLog(masked_email="x", recipient_hash="h", reason="r", status="sent", provider="resend",
                            created_at=AGORA - timedelta(days=500)))
            db.add(AsyncTask(id="velha-feita", task_type="esm", session_id="s", status="done", finished_at=AGORA - timedelta(days=90)))
            db.add(AsyncTask(id="velha-ativa", task_type="esm", session_id="s", status="running", created_at=AGORA - timedelta(days=90)))
            db.commit()
        maintenance.run_purge_expired_records(task_days=60)
        with SyncSessionLocal() as db:
            self.assertEqual([s.id for s in db.query(Session).all()], [viva])
            self.assertEqual(db.query(EmailLog).count(), 0)
            self.assertEqual([t.id for t in db.query(AsyncTask).all()], ["velha-ativa"])

    def test_saidas_orfas_antigas_sao_removidas(self):
        uid, _ = _usuario()
        _, (existente,) = _job(uid, JobStatus.COMPLETED)
        orfa = OUTPUTS / f"{uuid.uuid4()}_output.fasta"
        orfa_recente = OUTPUTS / f"{uuid.uuid4()}_output.fasta"
        for arq in (orfa, orfa_recente):
            arq.write_text("x")
        velho = (AGORA - timedelta(days=2)).timestamp()
        for arq in (orfa, Path(existente)):
            os.utime(arq, (velho, velho))
        maintenance.cleanup_orphan_outputs()
        self.assertFalse(orfa.exists())
        self.assertTrue(orfa_recente.exists())
        self.assertTrue(Path(existente).exists())


class TestUploadEExemplo(_Base):
    def test_upload_sem_commit_nao_fica_orfao(self):
        uid, _ = _usuario()
        h = _token(uid)
        from app.core.database import AsyncSessionLocal

        async def db_que_falha():
            async with AsyncSessionLocal() as db:
                original = db.commit

                async def commit():
                    # So o commit que grava o Job falha; os anteriores da rota passam
                    if any(isinstance(o, Job) for o in db.new):
                        raise RuntimeError("banco caiu no commit")
                    return await original()
                db.commit = commit
                yield db

        app.dependency_overrides[get_db] = db_que_falha
        uploads = STORAGE / "uploads" / "jobs"
        antes = set(uploads.iterdir()) if uploads.exists() else set()
        try:
            with self.assertRaises(RuntimeError):
                self.client.post("/api/v1/jobs/", headers=h, data={"mutation_type": "missense", "input_mode": "file"},
                                 files={"file": ("in.tsv", io.BytesIO(b"NP_1:p.A2V\n"), "text/plain")})
        finally:
            app.dependency_overrides.clear()
        depois = set(uploads.iterdir()) if uploads.exists() else set()
        self.assertEqual(depois - antes, set())

    def test_falha_ao_preparar_exemplo_remove_o_workspace(self):
        guest = STORAGE / "guest"
        antes = set(guest.iterdir()) if guest.exists() else set()
        with mock.patch("app.api.routes.processor.shutil.copyfile", side_effect=OSError("disco cheio")):
            resp = self.client.post("/api/v1/processor/run-example/missense")
        self.assertEqual(resp.status_code, 500)
        depois = set(guest.iterdir()) if guest.exists() else set()
        self.assertEqual([p.name for p in depois - antes], [])

    def test_visitante_recebe_resumo_no_zip(self):
        def falso(entrada, ref, fasta, tsv, dbf):
            Path(fasta).write_text(">p\nMK\n")
            Path(tsv).write_text("ProteinID\n")
            return {"aceitas": 1, "rejeitadas": [("NP_9:p.A1V", "proteina ausente")]}

        with mock.patch("app.api.routes.jobs.process_missense", side_effect=falso):
            resp = self.client.post("/api/v1/jobs/guest", data={"mutation_type": "missense", "input_mode": "text",
                                                                "input_text": "NP_1:p.A2V"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertIn("output_summary.json", zipfile.ZipFile(io.BytesIO(resp.content)).namelist())


if __name__ == "__main__":
    unittest.main()
