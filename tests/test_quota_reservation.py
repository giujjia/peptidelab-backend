"""Cota com texto de entrada, reserva de Jobs ativos e serializacao por usuario (I25)"""
import os
import sys
import tempfile
import unittest
import uuid
from types import SimpleNamespace
from unittest import mock

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
from app.auth.security import get_password_hash  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.job import Job, JobStatus  # noqa: E402
from app.api.routes import jobs as jobs_routes  # noqa: E402
from auth_helpers import token_com_sessao  # noqa: E402

engine = create_async_engine("sqlite+aiosqlite:///:memory:")
TestSessionLocal = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class TestQuotaReservation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def override_get_db():
            async with TestSessionLocal() as s:
                yield s

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)
        async with TestSessionLocal() as db:
            self.user = User(email="cota@example.com", hashed_password=get_password_hash("senha123"), is_verified=True)
            db.add(self.user)
            await db.commit()
            await db.refresh(self.user)
        self.headers = {"Authorization": f"Bearer {await token_com_sessao(TestSessionLocal, self.user.id)}"}
        self.tmp = tempfile.TemporaryDirectory()

    async def asyncTearDown(self):
        app.dependency_overrides.clear()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        self.tmp.cleanup()

    async def _job(self, status=JobStatus.COMPLETED, input_text=None, file_bytes=0):
        file_url = None
        if file_bytes:
            file_url = os.path.join(self.tmp.name, f"{uuid.uuid4()}.txt")
            with open(file_url, "w") as f:
                f.write("A" * file_bytes)
        async with TestSessionLocal() as db:
            db.add(Job(user_id=self.user.id, mutation_type="missense", input_mode="text",
                       input_text=input_text, file_url=file_url, status=status))
            await db.commit()

    def _submeter(self):
        return self.client.post("/api/v1/jobs/", headers=self.headers,
                                data={"mutation_type": "missense", "input_mode": "text", "input_text": "NP_1:p.Ala5Gly"})

    async def test_texto_de_entrada_conta_na_cota(self):
        settings.USER_STORAGE_QUOTA = 100
        await self._job(input_text="A" * 150)
        resp = self._submeter()
        self.assertEqual(resp.status_code, 400)
        self.assertIn("Cota de armazenamento excedida", resp.json()["detail"])

    async def test_job_ativo_reserva_saida_estimada(self):
        settings.USER_STORAGE_QUOTA = 100
        # 30 bytes de entrada pendente reservam 30 + 3 * 30 = 120 bytes
        await self._job(status=JobStatus.PENDING, file_bytes=30)
        self.assertEqual(self._submeter().status_code, 400)

    async def test_job_concluido_conta_somente_arquivos_reais(self):
        settings.USER_STORAGE_QUOTA = 100
        await self._job(status=JobStatus.COMPLETED, file_bytes=30)
        self.assertEqual(self._submeter().status_code, 201)

    async def test_limite_de_jobs_ativos_por_usuario(self):
        for _ in range(settings.JOBS_MAX_ACTIVE_USER):
            await self._job(status=JobStatus.PENDING)
        resp = self._submeter()
        self.assertEqual(resp.status_code, 429)

    async def test_mensagem_usa_valor_configurado(self):
        settings.USER_STORAGE_QUOTA = 10 * 1024 * 1024
        await self._job(file_bytes=10 * 1024 * 1024)
        detalhe = self._submeter().json()["detail"]
        self.assertIn("10 MB", detalhe)
        self.assertNotIn("200 MB", detalhe)

    async def test_trava_por_usuario_no_postgres(self):
        executadas = []
        fake_db = SimpleNamespace(
            bind=SimpleNamespace(dialect=SimpleNamespace(name="postgresql")),
            execute=mock.AsyncMock(side_effect=lambda stmt, params=None: executadas.append((str(stmt), params))),
        )
        await jobs_routes._travar_cota_do_usuario(fake_db, self.user.id)
        self.assertEqual(len(executadas), 1)
        self.assertIn("pg_advisory_xact_lock", executadas[0][0])

    async def test_trava_ignorada_no_sqlite(self):
        fake_db = SimpleNamespace(bind=SimpleNamespace(dialect=SimpleNamespace(name="sqlite")), execute=mock.AsyncMock())
        await jobs_routes._travar_cota_do_usuario(fake_db, self.user.id)
        fake_db.execute.assert_not_called()


if __name__ == "__main__":
    unittest.main()
