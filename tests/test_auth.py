import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from fastapi.testclient import TestClient
from sqlalchemy import select, update, delete
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession
from sqlalchemy.orm import sessionmaker
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from auth_helpers import token_com_sessao  # noqa: E402
from app.main import app
from app.core.database import Base, get_db
from app.core.config import settings
from app.core.rate_limiter import limites_memoria, lock_memoria
from app.models.user import User
from app.models.session import Session
from app.models.password_reset import PasswordReset
from app.models.email_verification import EmailVerification
from app.models.email_rate_limit import EmailRateLimit
from app.services.email_service import enviar_email
import hashlib

test_engine = create_async_engine("sqlite+aiosqlite:///:memory:", echo=False)
TestSessionLocal = sessionmaker(
    test_engine, class_=AsyncSession, expire_on_commit=False
)

class TestAuthAndEmailVerificationFull(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self._orig_req_email = settings.REQUIRE_EMAIL_VERIFICATION
        settings.REQUIRE_EMAIL_VERIFICATION = True
        with lock_memoria:
            limites_memoria.clear()

        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        self.client = TestClient(app)

        async def override_get_db():
            async with TestSessionLocal() as session:
                yield session
        app.dependency_overrides[get_db] = override_get_db

    async def asyncTearDown(self):
        settings.REQUIRE_EMAIL_VERIFICATION = self._orig_req_email
        app.dependency_overrides.clear()
        async with test_engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)

    # 1. Cadastro cria usuário com is_verified=False e dispara e-mail
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_cadastro_cria_usuario_nao_verificado_e_dispara_email(self, mock_email):
        resp = self.client.post(
            "/api/v1/auth/register",
            json={"email": "cad1@peptidelab.com", "password": "senha_segura_123"}
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertFalse(data["is_verified"])
        mock_email.assert_called_once()
        self.assertEqual(mock_email.call_args[0][1], "cad1@peptidelab.com")

    # 2. Login antes da confirmação é bloqueado (HTTP 403)
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_login_antes_da_confirmacao_bloqueado(self, mock_email):
        self.client.post(
            "/api/v1/auth/register",
            json={"email": "cad2@peptidelab.com", "password": "senha_segura_123"}
        )
        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={"email": "cad2@peptidelab.com", "password": "senha_segura_123"}
        )
        self.assertEqual(login_resp.status_code, 403)
        self.assertIn("Conta não verificada", login_resp.json()["detail"])

    # 3. Token válido verifica usuário e login funciona
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_token_valido_verifica_usuario_e_permite_login(self, mock_email):
        self.client.post(
            "/api/v1/auth/register",
            json={"email": "cad3@peptidelab.com", "password": "senha_segura_123"}
        )

        test_token = "token_raw_valido_123"
        test_hash = hashlib.sha256(test_token.encode()).hexdigest()

        async with TestSessionLocal() as session:
            res = await session.execute(select(User).where(User.email == "cad3@peptidelab.com"))
            user = res.scalars().first()
            ver_rec = EmailVerification(
                token_hash=test_hash,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24)
            )
            session.add(ver_rec)
            await session.commit()

        # Confirmar via POST /verify-email
        v_resp = self.client.post("/api/v1/auth/verify-email", json={"token": test_token})
        self.assertEqual(v_resp.status_code, 200)

        # Login após confirmação funciona
        login_resp = self.client.post(
            "/api/v1/auth/login",
            json={"email": "cad3@peptidelab.com", "password": "senha_segura_123"}
        )
        self.assertEqual(login_resp.status_code, 200)
        self.assertIn("access_token", login_resp.json())

    # 4. Token expirado é rejeitado
    async def test_token_expirado_rejeitado(self):
        async with TestSessionLocal() as session:
            user = User(email="exp@peptidelab.com", hashed_password="pwd", is_verified=False)
            session.add(user)
            await session.commit()
            await session.refresh(user)

            t_raw = "token_expirado_val"
            t_hash = hashlib.sha256(t_raw.encode()).hexdigest()
            session.add(EmailVerification(
                token_hash=t_hash,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) - timedelta(minutes=10)
            ))
            await session.commit()

        resp = self.client.post("/api/v1/auth/verify-email", json={"token": t_raw})
        self.assertEqual(resp.status_code, 400)

    # 5. Token inválido é rejeitado
    async def test_token_invalido_rejeitado(self):
        resp = self.client.post("/api/v1/auth/verify-email", json={"token": "nao_existe_token"})
        self.assertEqual(resp.status_code, 400)

    # 6. Token utilizado é rejeitado (uso único)
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_token_utilizado_rejeitado(self, mock_email):
        self.client.post(
            "/api/v1/auth/register",
            json={"email": "single_use@peptidelab.com", "password": "senha_segura_123"}
        )
        t_raw = "token_unico_123"
        t_hash = hashlib.sha256(t_raw.encode()).hexdigest()

        async with TestSessionLocal() as session:
            res = await session.execute(select(User).where(User.email == "single_use@peptidelab.com"))
            user = res.scalars().first()
            session.add(EmailVerification(
                token_hash=t_hash,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(hours=24)
            ))
            await session.commit()

        # Primeira tentativa funciona
        resp1 = self.client.post("/api/v1/auth/verify-email", json={"token": t_raw})
        self.assertEqual(resp1.status_code, 200)

        # Segunda tentativa deve falhar
        resp2 = self.client.post("/api/v1/auth/verify-email", json={"token": t_raw})
        self.assertEqual(resp2.status_code, 400)

    # 7. Token anterior é invalidado após resend
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_token_anterior_invalidado_apos_resend(self, mock_email):
        self.client.post(
            "/api/v1/auth/register",
            json={"email": "inval_resend@peptidelab.com", "password": "senha_segura_123"}
        )
        t_old = "old_token_123"
        t_old_hash = hashlib.sha256(t_old.encode()).hexdigest()

        async with TestSessionLocal() as session:
            res = await session.execute(select(User).where(User.email == "inval_resend@peptidelab.com"))
            user = res.scalars().first()
            user.is_verified = False
            session.add(user)

            res_v = await session.execute(select(EmailVerification).where(EmailVerification.user_id == user.id))
            verif = res_v.scalars().first()
            if verif:
                verif.token_hash = t_old_hash
                session.add(verif)
            else:
                session.add(EmailVerification(
                    token_hash=t_old_hash,
                    user_id=user.id,
                    expires_at=datetime.now(timezone.utc) + timedelta(hours=24)
                ))
            await session.execute(delete(EmailRateLimit))
            await session.commit()

        # Resend chamado
        resp_resend = self.client.post("/api/v1/auth/resend-verification", json={"email": "inval_resend@peptidelab.com"})
        self.assertEqual(resp_resend.status_code, 200)

        # Tentar usar token antigo deve falhar com 400
        resp_old = self.client.post("/api/v1/auth/verify-email", json={"token": t_old})
        self.assertEqual(resp_old.status_code, 400)

    # 8. Resend para usuário já verificado não envia e-mail
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_resend_usuario_ja_verificado_nao_envia_email(self, mock_email):
        async with TestSessionLocal() as session:
            user = User(email="verified@peptidelab.com", hashed_password="pwd", is_verified=True)
            session.add(user)
            await session.commit()

        resp = self.client.post("/api/v1/auth/resend-verification", json={"email": "verified@peptidelab.com"})
        self.assertEqual(resp.status_code, 200)
        mock_email.assert_not_called()

    # 9. Resend possui anti-enumeração
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_resend_anti_enumeracao(self, mock_email):
        resp = self.client.post("/api/v1/auth/resend-verification", json={"email": "fake_user@peptidelab.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("Se houver uma conta pendente", resp.json()["message"])
        mock_email.assert_not_called()

    # 10. Resend possui rate limiting (1 a cada 2 min)
    @patch("app.api.routes.auth.enviar_email_verificacao")
    async def test_resend_rate_limiting(self, mock_email):
        async with TestSessionLocal() as session:
            user = User(email="rl_resend@peptidelab.com", hashed_password="pwd", is_verified=False)
            session.add(user)
            await session.commit()

        # 1ª chamada OK
        resp1 = self.client.post("/api/v1/auth/resend-verification", json={"email": "rl_resend@peptidelab.com"})
        self.assertEqual(resp1.status_code, 200)

        # 2ª chamada imediata é bloqueada com HTTP 429
        resp2 = self.client.post("/api/v1/auth/resend-verification", json={"email": "rl_resend@peptidelab.com"})
        self.assertEqual(resp2.status_code, 429)

    # 11. Forgot-password possui anti-enumeração
    @patch("app.api.routes.auth.enviar_email_recuperacao")
    async def test_forgot_password_anti_enumeracao(self, mock_email):
        resp = self.client.post("/api/v1/auth/forgot-password", json={"email": "nonexistent_forgot@peptidelab.com"})
        self.assertEqual(resp.status_code, 200)
        self.assertIn("instruções de redefinição", resp.json()["message"])

    # 12. Novo reset invalida token de reset anterior
    @patch("app.api.routes.auth.enviar_email_recuperacao")
    async def test_novo_reset_invalida_token_anterior(self, mock_email):
        async with TestSessionLocal() as session:
            user = User(email="forgot_old@peptidelab.com", hashed_password="pwd", is_verified=True)
            session.add(user)
            await session.commit()
            await session.refresh(user)

            t_old = "reset_old_raw"
            t_old_hash = hashlib.sha256(t_old.encode()).hexdigest()
            session.add(PasswordReset(
                token_hash=t_old_hash,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=15)
            ))
            await session.commit()

        # Solicitar nova redefinição
        self.client.post("/api/v1/auth/forgot-password", json={"email": "forgot_old@peptidelab.com"})

        # Tentar redefinir com token antigo deve falhar
        resp = self.client.post("/api/v1/auth/reset-password", json={"token": t_old, "new_password": "newpassword123"})
        self.assertEqual(resp.status_code, 400)

    # 13. Reset token é de uso único
    async def test_reset_token_uso_unico(self):
        async with TestSessionLocal() as session:
            user = User(email="reset_single@peptidelab.com", hashed_password="pwd", is_verified=True)
            session.add(user)
            await session.commit()
            await session.refresh(user)

            t_raw = "reset_single_raw"
            t_hash = hashlib.sha256(t_raw.encode()).hexdigest()
            session.add(PasswordReset(
                token_hash=t_hash,
                user_id=user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(minutes=15)
            ))
            await session.commit()

        # 1ª utilização OK
        resp1 = self.client.post("/api/v1/auth/reset-password", json={"token": t_raw, "new_password": "newpassword123"})
        self.assertEqual(resp1.status_code, 200)

        # 2ª utilização deve falhar
        resp2 = self.client.post("/api/v1/auth/reset-password", json={"token": t_raw, "new_password": "newpassword456"})
        self.assertEqual(resp2.status_code, 400)

    # 14. Tratamento de falha no serviço de envio de email
    @patch("app.services.email_service.enviar_email_resend_api")
    async def test_tratamento_falha_servico_smtp(self, mock_resend):
        mock_resend.return_value = False
        async with TestSessionLocal() as session:
            resultado = await enviar_email(session, "test@example.com", "Assunto", "<p>Teste</p>")
            self.assertFalse(resultado)

    # 15. Proteção de rota /admin/email-usage contra anônimos e usuários não-admin
    async def test_admin_email_usage_seguranca(self):
        # 15a. Anônimo recebe 401/403
        resp_anon = self.client.get("/api/v1/auth/admin/email-usage")
        self.assertIn(resp_anon.status_code, (401, 403))

        # 15b. Usuário comum (role='user') recebe 403
        async with TestSessionLocal() as session:
            u_common = User(email="common_user@peptidelab.com", hashed_password="pwd", is_verified=True, role="user")
            u_admin = User(email="admin_user@peptidelab.com", hashed_password="pwd", is_verified=True, role="admin")
            session.add(u_common)
            session.add(u_admin)
            await session.commit()
            await session.refresh(u_common)
            await session.refresh(u_admin)
            common_id = str(u_common.id)
            admin_id = str(u_admin.id)

        from app.auth.security import create_access_token
        token_common = await token_com_sessao(TestSessionLocal, common_id)
        token_admin = await token_com_sessao(TestSessionLocal, admin_id)

        resp_common = self.client.get(
            "/api/v1/auth/admin/email-usage",
            headers={"Authorization": f"Bearer {token_common}"}
        )
        self.assertEqual(resp_common.status_code, 403)
        self.assertIn("Acesso restrito a administradores", resp_common.json().get("detail", ""))

        # 15c. Usuário admin (role='admin') recebe 200
        resp_admin = self.client.get(
            "/api/v1/auth/admin/email-usage",
            headers={"Authorization": f"Bearer {token_admin}"}
        )
        self.assertEqual(resp_admin.status_code, 200)
        self.assertIn("sent_count", resp_admin.json())

