"""Identidade unica entre rotas obrigatorias e opcionais (I02), sessao do cadastro (I03) e logout (I40)"""
import hashlib
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch, AsyncMock

from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.database import Base, get_db  # noqa: E402
from app.auth.security import create_access_token, get_password_hash  # noqa: E402
from app.models.user import User  # noqa: E402
from app.models.session import Session  # noqa: E402

engine = create_async_engine("sqlite+aiosqlite:///:memory:")
TestingSession = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Rota opcional usada como sonda: lista Jobs do usuario ou [] para visitante
ROTA_OPCIONAL = "/api/v1/analysis/jobs"
ROTA_ESTRITA = "/api/v1/jobs/"


class TestAuthSessions(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        async def override_get_db():
            async with TestingSession() as s:
                yield s

        app.dependency_overrides[get_db] = override_get_db
        self.client = TestClient(app)
        self.orig_verif = settings.REQUIRE_EMAIL_VERIFICATION

    async def asyncTearDown(self):
        settings.REQUIRE_EMAIL_VERIFICATION = self.orig_verif
        app.dependency_overrides.clear()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

    async def _usuario(self, verificado=True, email=None):
        async with TestingSession() as s:
            u = User(email=email or f"{uuid.uuid4().hex[:8]}@example.com",
                     hashed_password=get_password_hash("senha123"), is_verified=verificado)
            s.add(u)
            await s.commit()
            await s.refresh(u)
            return u

    async def _token_com_sessao(self, user, revogada=False, expirada=False, outro_dono=None):
        sid = uuid.uuid4()
        token = create_access_token({"sub": str(user.id), "sid": str(sid)})
        agora = datetime.now(timezone.utc)
        async with TestingSession() as s:
            s.add(Session(
                id=sid,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                user_id=(outro_dono or user).id,
                expires_at=agora - timedelta(minutes=1) if expirada else agora + timedelta(days=1),
                revoked_at=agora if revogada else None,
            ))
            await s.commit()
        return token

    def _get(self, rota, token=None):
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        return self.client.get(rota, headers=headers)

    # I02 rotas opcionais

    async def test_opcional_sem_token_e_visitante(self):
        self.assertEqual(self._get(ROTA_OPCIONAL).status_code, 200)

    async def test_opcional_token_valido_e_usuario(self):
        user = await self._usuario()
        resp = self._get(ROTA_OPCIONAL, await self._token_com_sessao(user))
        self.assertEqual(resp.status_code, 200)

    async def test_opcional_token_revogado_401(self):
        user = await self._usuario()
        self.assertEqual(self._get(ROTA_OPCIONAL, await self._token_com_sessao(user, revogada=True)).status_code, 401)

    async def test_opcional_sessao_expirada_401(self):
        user = await self._usuario()
        self.assertEqual(self._get(ROTA_OPCIONAL, await self._token_com_sessao(user, expirada=True)).status_code, 401)

    async def test_opcional_token_sem_sid_401(self):
        user = await self._usuario()
        self.assertEqual(self._get(ROTA_OPCIONAL, create_access_token({"sub": str(user.id)})).status_code, 401)

    async def test_opcional_sid_inexistente_401(self):
        user = await self._usuario()
        token = create_access_token({"sub": str(user.id), "sid": str(uuid.uuid4())})
        self.assertEqual(self._get(ROTA_OPCIONAL, token).status_code, 401)

    async def test_opcional_token_lixo_401(self):
        self.assertEqual(self._get(ROTA_OPCIONAL, "abc.def.ghi").status_code, 401)

    async def test_opcional_conta_nao_verificada_vira_visitante(self):
        settings.REQUIRE_EMAIL_VERIFICATION = True
        user = await self._usuario(verificado=False)
        token = await self._token_com_sessao(user)
        with patch("app.api.routes.analysis.select") as sel:
            resp = self._get(ROTA_OPCIONAL, token)
            sel.assert_not_called()
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json(), [])

    async def test_conta_nao_verificada_liberada_quando_flag_desligada(self):
        settings.REQUIRE_EMAIL_VERIFICATION = False
        user = await self._usuario(verificado=False)
        token = await self._token_com_sessao(user)
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 200)

    # I02 e I03 rota estrita

    async def test_estrita_sid_inexistente_401(self):
        user = await self._usuario()
        token = create_access_token({"sub": str(user.id), "sid": str(uuid.uuid4())})
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 401)

    async def test_estrita_sessao_de_outro_usuario_401(self):
        user = await self._usuario()
        outro = await self._usuario()
        token = await self._token_com_sessao(user, outro_dono=outro)
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 401)

    async def test_estrita_hash_de_outro_token_401(self):
        user = await self._usuario()
        token = await self._token_com_sessao(user)
        payload_sid = token  # mesmo sid com assinatura nova gera hash diferente
        from app.auth.security import JWT_SECRET, JWT_ALGORITHM
        import jwt
        dados = jwt.decode(payload_sid, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        forjado = create_access_token({"sub": dados["sub"], "sid": dados["sid"]}, expires_delta=timedelta(hours=2))
        self.assertEqual(self._get(ROTA_ESTRITA, forjado).status_code, 401)

    async def test_estrita_token_valido_200(self):
        user = await self._usuario()
        self.assertEqual(self._get(ROTA_ESTRITA, await self._token_com_sessao(user)).status_code, 200)

    # I03 cadastro

    async def test_cadastro_sem_verificacao_cria_sessao_revogavel(self):
        settings.REQUIRE_EMAIL_VERIFICATION = False
        resp = self.client.post("/api/v1/auth/register", json={"email": "novo@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 201)
        token = resp.json()["access_token"]
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}).status_code, 200)
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 401)
        self.assertEqual(self._get(ROTA_OPCIONAL, token).status_code, 401)

    async def test_cadastro_pendente_nao_devolve_token(self):
        settings.REQUIRE_EMAIL_VERIFICATION = True
        with patch("app.api.routes.auth.enviar_email_verificacao", return_value=True), \
             patch("app.api.routes.auth.verificar_email_dominio", AsyncMock(return_value=(True, ""))):
            resp = self.client.post("/api/v1/auth/register", json={"email": "pendente@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 201)
        self.assertFalse(resp.json()["is_verified"])
        self.assertNotIn("access_token", resp.json())

    # I40 logout

    async def test_logout_revoga_nas_duas_dependencias(self):
        user = await self._usuario()
        token = await self._token_com_sessao(user)
        self.assertEqual(self.client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"}).status_code, 200)
        self.assertEqual(self._get(ROTA_ESTRITA, token).status_code, 401)
        self.assertEqual(self._get(ROTA_OPCIONAL, token).status_code, 401)

    async def test_logout_falha_de_banco_nao_responde_sucesso(self):
        user = await self._usuario()
        token = await self._token_com_sessao(user)

        async def db_quebrado():
            class Quebrado:
                async def execute(self, *a, **k):
                    raise RuntimeError("banco indisponivel")
            yield Quebrado()

        app.dependency_overrides[get_db] = db_quebrado
        resp = self.client.post("/api/v1/auth/logout", headers={"Authorization": f"Bearer {token}"})
        self.assertGreaterEqual(resp.status_code, 500)


if __name__ == "__main__":
    unittest.main()
