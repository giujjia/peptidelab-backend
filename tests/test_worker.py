import os
import unittest
import json
import uuid
from unittest.mock import MagicMock, patch
from datetime import datetime, timedelta
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from app.core.database import Base
from app.models.user import User
from app.models.session import Session
from app.models.email_verification import EmailVerification
from app.models.password_reset import PasswordReset
from app.models.job import Job, JobStatus
from app.models.async_task import AsyncTask
from app.schemas.job import MutationType
from app.worker.job_runner import run_job_by_id, run_async_task_by_id
from app.worker.maintenance import reap_stuck_tasks, run_purge_deleted_accounts

TEST_DB_URL = "sqlite:///test_worker_sync.db"
TEST_STORAGE = os.path.abspath(os.path.join(os.path.dirname(__file__), "test_storage_worker"))
os.makedirs(TEST_STORAGE, exist_ok=True)
os.environ["TEST_STORAGE_PATH"] = TEST_STORAGE

class TestSprint4Worker(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.engine = create_engine(TEST_DB_URL)
        Base.metadata.create_all(cls.engine)
        cls.SessionLocal = sessionmaker(bind=cls.engine)

    @classmethod
    def tearDownClass(cls):
        cls.engine.dispose()
        if os.path.exists("test_worker_sync.db"):
            os.remove("test_worker_sync.db")
        import shutil
        if os.path.exists(TEST_STORAGE):
            shutil.rmtree(TEST_STORAGE)

    def setUp(self):
        # Limpa tabelas antes de cada teste
        with self.SessionLocal() as db:
            db.query(Job).delete()
            db.query(AsyncTask).delete()
            db.query(User).delete()
            db.commit()

        # Cria usuario de teste (UUID nativo)
        with self.SessionLocal() as db:
            user = User(
                email="worker_test@peptidelab.com",
                hashed_password="mock"
            )
            db.add(user)
            db.commit()
            db.refresh(user)
            self.test_user_id = user.id

    @patch("app.worker.job_runner.SyncSessionLocal")
    @patch("app.worker.job_runner.process_missense")
    def test_run_job_sucesso(self, mock_process_missense, mock_sync_session):
        mock_sync_session.return_value = self.SessionLocal()

        # 1. Cria um Job pendente no banco de dados de teste
        with self.SessionLocal() as db:
            job_uuid = uuid.uuid4()
            job = Job(
                id=job_uuid,
                user_id=self.test_user_id,
                mutation_type=MutationType.missense,
                input_mode="text",
                input_text="A1BG:p.M1V",
                status=JobStatus.PENDING,
                attempts=1,
                max_attempts=3
            )
            db.add(job)
            db.commit()

        # 2. Executa o runner
        run_job_by_id(str(job_uuid))

        # 3. Valida que o job foi concluído e os paths salvos
        with self.SessionLocal() as db:
            updated_job = db.get(Job, job_uuid)
            self.assertEqual(updated_job.status, JobStatus.COMPLETED)
            self.assertIsNotNone(updated_job.output_fasta_path)
            self.assertIsNotNone(updated_job.finished_at)

    @patch("app.worker.job_runner.SyncSessionLocal")
    @patch("app.worker.job_runner.run_esm_analysis")
    def test_run_async_task_esm(self, mock_run_esm, mock_sync_session):
        mock_sync_session.return_value = self.SessionLocal()

        payload = {
            "sheet_name": "sheet1",
            "col_sequence": "seq",
            "col_position": "pos",
            "col_old_aa": "old",
            "col_new_aa": "new"
        }

        # 1. Cria uma AsyncTask pendente
        with self.SessionLocal() as db:
            task = AsyncTask(
                id="task-esm-123",
                task_type="esm",
                session_id="session-123",
                status="pending",
                payload=json.dumps(payload)
            )
            db.add(task)
            db.commit()

        # 2. Executa a tarefa no runner
        run_async_task_by_id("task-esm-123")

        # 3. Valida chamada ao service ESM
        mock_run_esm.assert_called_once_with(
            task_id="task-esm-123",
            session_id="session-123",
            sheet_name="sheet1",
            col_sequence="seq",
            col_position="pos",
            col_old_aa="old",
            col_new_aa="new",
            user_email=None,
            notify_email=False,
            job_id=None
        )

    @patch("app.worker.maintenance.SyncSessionLocal")
    def test_reaper_reset_tentativa(self, mock_sync_session):
        mock_sync_session.return_value = self.SessionLocal()

        # 1. Cria Job e AsyncTask travados com heartbeat antigo mas tentativas < max
        with self.SessionLocal() as db:
            job_uuid = uuid.uuid4()
            job = Job(
                id=job_uuid,
                user_id=self.test_user_id,
                mutation_type=MutationType.missense,
                input_mode="text",
                status=JobStatus.PROCESSING,
                heartbeat_at=datetime.utcnow() - timedelta(minutes=5),
                attempts=1,
                max_attempts=3
            )
            task = AsyncTask(
                id="task-stuck-1",
                task_type="esm",
                session_id="sess-1",
                status="running",
                heartbeat_at=datetime.utcnow() - timedelta(minutes=5),
                attempts=1,
                max_attempts=3
            )
            db.add(job)
            db.add(task)
            db.commit()

        # 2. Executa o reaper
        reap_stuck_tasks()

        # 3. Valida se foram resetados para pendente
        with self.SessionLocal() as db:
            updated_job = db.get(Job, job_uuid)
            updated_task = db.get(AsyncTask, "task-stuck-1")
            
            self.assertEqual(updated_job.status, JobStatus.PENDING)
            self.assertIsNone(updated_job.heartbeat_at)
            
            self.assertEqual(updated_task.status, "pending")
            self.assertIsNone(updated_task.heartbeat_at)

    @patch("app.worker.maintenance.SyncSessionLocal")
    def test_reaper_falhar_excesso_tentativas(self, mock_sync_session):
        mock_sync_session.return_value = self.SessionLocal()

        # 1. Cria Job e AsyncTask travados com tentativas = max
        with self.SessionLocal() as db:
            job_uuid = uuid.uuid4()
            job = Job(
                id=job_uuid,
                user_id=self.test_user_id,
                mutation_type=MutationType.missense,
                input_mode="text",
                status=JobStatus.PROCESSING,
                heartbeat_at=datetime.utcnow() - timedelta(minutes=5),
                attempts=3,
                max_attempts=3
            )
            task = AsyncTask(
                id="task-stuck-2",
                task_type="esm",
                session_id="sess-2",
                status="running",
                heartbeat_at=datetime.utcnow() - timedelta(minutes=5),
                attempts=3,
                max_attempts=3
            )
            db.add(job)
            db.add(task)
            db.commit()

        # 2. Executa o reaper
        reap_stuck_tasks()

        # 3. Valida se foram marcados como FAILED/error
        with self.SessionLocal() as db:
            updated_job = db.get(Job, job_uuid)
            updated_task = db.get(AsyncTask, "task-stuck-2")
            
            self.assertEqual(updated_job.status, JobStatus.FAILED)
            self.assertIn("Excesso de tentativas", updated_job.error_message)
            
            self.assertEqual(updated_task.status, "error")
            self.assertIn("Excesso de tentativas", updated_task.error)

    @patch("app.worker.maintenance.SyncSessionLocal")
    def test_purge_deleted_accounts_with_related_records(self, mock_sync_session):
        mock_sync_session.return_value = self.SessionLocal()

        now_utc = datetime.utcnow()
        # 1. Cria usuário soft-deleted há mais de 60 dias
        with self.SessionLocal() as db:
            user_exp = User(
                email="purge_me@peptidelab.com",
                hashed_password="pwd",
                deleted_at=now_utc - timedelta(days=65)
            )
            user_active = User(
                email="keep_me@peptidelab.com",
                hashed_password="pwd",
                deleted_at=now_utc - timedelta(days=30)
            )
            db.add(user_exp)
            db.add(user_active)
            db.commit()
            db.refresh(user_exp)
            db.refresh(user_active)
            exp_id = user_exp.id
            active_id = user_active.id

            # Insere registros filhos vinculados ao usuário expirado
            job_exp_id = uuid.uuid4()
            sess_exp_id = uuid.uuid4()
            verif_exp_id = uuid.uuid4()
            pwd_exp_id = uuid.uuid4()

            job_exp = Job(
                id=job_exp_id,
                user_id=exp_id,
                mutation_type="missense",
                input_mode="text",
                status=JobStatus.COMPLETED
            )
            sess_exp = Session(
                id=sess_exp_id,
                token_hash="sess_hash_1",
                user_id=exp_id,
                expires_at=now_utc + timedelta(days=1)
            )
            verif_exp = EmailVerification(
                id=verif_exp_id,
                token_hash="verif_hash_1",
                user_id=exp_id,
                expires_at=now_utc + timedelta(days=1)
            )
            pwd_exp = PasswordReset(
                id=pwd_exp_id,
                token_hash="pwd_hash_1",
                user_id=exp_id,
                expires_at=now_utc + timedelta(minutes=15)
            )
            db.add_all([job_exp, sess_exp, verif_exp, pwd_exp])
            db.commit()

        # 2. Executa a rotina de expurgo
        run_purge_deleted_accounts()

        # 3. Valida que o usuário expirado e todas as suas tabelas filhas foram removidos
        with self.SessionLocal() as db:
            self.assertIsNone(db.get(User, exp_id))
            self.assertIsNone(db.get(Job, job_exp_id))
            self.assertIsNone(db.get(Session, sess_exp_id))
            self.assertIsNone(db.get(EmailVerification, verif_exp_id))
            self.assertIsNone(db.get(PasswordReset, pwd_exp_id))

            # Valida que o usuário com 30 dias de soft-delete foi preservado
            self.assertIsNotNone(db.get(User, active_id))

