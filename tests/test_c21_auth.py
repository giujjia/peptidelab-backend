"""Revisao integral de 31/10/2026 (C21): sessao do login e do cadastro grava o IP de get_client_ip (V01)"""
import os
import sys
import unittest
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth.security import get_password_hash  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.email_rate_limit import EmailRateLimit  # noqa: E402
from app.models.email_verification import EmailVerification  # noqa: E402
from app.models.password_reset import PasswordReset  # noqa: E402
from app.models.session import Session  # noqa: E402
from app.models.user import User  # noqa: E402

ALLOW_LIMIT = mock.patch("app.core.rate_limiter.verificar_limite", mock.AsyncMock(return_value=True))
# IP que o Nginx informou em X-Real-IP, ja validado por get_client_ip
CLIENT_IP = mock.patch("app.api.routes.auth.get_client_ip", return_value="203.0.113.7")


class TestSessionIp(unittest.TestCase):
    def setUp(self):
        with SyncSessionLocal() as db:
            for model in (Session, PasswordReset, EmailVerification, EmailRateLimit, User):
                db.query(model).delete()
            db.commit()
        self.client = TestClient(app)
        self.original_verification = settings.REQUIRE_EMAIL_VERIFICATION

    def tearDown(self):
        settings.REQUIRE_EMAIL_VERIFICATION = self.original_verification

    def _session_ips(self):
        with SyncSessionLocal() as db:
            return [s.ip_address for s in db.query(Session).all()]

    def test_login_stores_client_ip(self):
        with SyncSessionLocal() as db:
            db.add(User(email="ip@example.com", hashed_password=get_password_hash("senha123"), is_verified=True))
            db.commit()
        with ALLOW_LIMIT, CLIENT_IP:
            resp = self.client.post("/api/v1/auth/login", json={"email": "ip@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self._session_ips(), ["203.0.113.7"])

    def test_register_stores_client_ip(self):
        settings.REQUIRE_EMAIL_VERIFICATION = False
        with ALLOW_LIMIT, CLIENT_IP:
            resp = self.client.post("/api/v1/auth/register", json={"email": "novo-ip@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertEqual(self._session_ips(), ["203.0.113.7"])
