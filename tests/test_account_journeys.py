"""Jornadas de conta: reset revoga sessoes (I20), escape e logs mascarados (I23), bloqueio com janela (I38),
regras unicas de e-mail e senha (I44), politica DNS (I47) e cooldown uniforme (I49)"""
import hashlib
import os
import socket
import sys
import types
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.auth.security import create_access_token, get_password_hash, hash_token  # noqa: E402
from app.core import login_lockout  # noqa: E402
from app.core.config import settings  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.email_rate_limit import EmailRateLimit  # noqa: E402
from app.models.email_verification import EmailVerification  # noqa: E402
from app.models.password_reset import PasswordReset  # noqa: E402
from app.models.session import Session  # noqa: E402
from app.models.user import User  # noqa: E402
from app.schemas.user import normalizar_email, validar_senha_forte  # noqa: E402
from app.services import email_service, email_validator_service  # noqa: E402

LIBERAR_LIMITE = mock.patch("app.core.rate_limiter.verificar_limite", mock.AsyncMock(return_value=True))


def _usuario(email, senha="senha123", verificado=True):
    with SyncSessionLocal() as db:
        u = User(email=email, hashed_password=get_password_hash(senha), is_verified=verificado)
        db.add(u)
        db.commit()
        return u.id


def _token(uid):
    sid = uuid.uuid4()
    token = create_access_token({"sub": str(uid), "sid": str(sid)})
    with SyncSessionLocal() as db:
        db.add(Session(id=sid, token_hash=hash_token(token), user_id=uid,
                       expires_at=datetime.now(timezone.utc) + timedelta(days=1)))
        db.commit()
    return token


def _reset(uid, token):
    with SyncSessionLocal() as db:
        db.add(PasswordReset(token_hash=hashlib.sha256(token.encode()).hexdigest(), user_id=uid,
                             expires_at=datetime.now(timezone.utc) + timedelta(minutes=15)))
        db.commit()


class _Base(unittest.TestCase):
    def setUp(self):
        with SyncSessionLocal() as db:
            for model in (Session, PasswordReset, EmailVerification, EmailRateLimit, User):
                db.query(model).delete()
            db.commit()
        self.client = TestClient(app)


class TestResetDeSenha(_Base):
    def test_reset_revoga_sessoes_e_outros_links(self):
        uid = _usuario("r@example.com")
        antigo = _token(uid)
        self.assertEqual(self.client.get("/api/v1/jobs/", headers={"Authorization": f"Bearer {antigo}"}).status_code, 200)
        _reset(uid, "link-1")
        _reset(uid, "link-2")
        resp = self.client.post("/api/v1/auth/reset-password", json={"token": "link-1", "new_password": "nova-senha"})
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(self.client.get("/api/v1/jobs/", headers={"Authorization": f"Bearer {antigo}"}).status_code, 401)
        segundo = self.client.post("/api/v1/auth/reset-password", json={"token": "link-2", "new_password": "outra-senha"})
        self.assertEqual(segundo.status_code, 400)
        with LIBERAR_LIMITE:
            login = self.client.post("/api/v1/auth/login", json={"email": "r@example.com", "password": "nova-senha"})
        self.assertEqual(login.status_code, 200)


class TestBloqueioDeLogin(_Base):
    def setUp(self):
        super().setUp()
        _usuario("b@example.com")
        self.agora = [1_000_000.0]
        self.relogio = mock.patch.object(login_lockout, "time", types.SimpleNamespace(time=lambda: self.agora[0]))
        self.relogio.start()

    def tearDown(self):
        self.relogio.stop()

    def _errar(self):
        with LIBERAR_LIMITE:
            return self.client.post("/api/v1/auth/login", json={"email": "b@example.com", "password": "errada"}).status_code

    def test_bloqueio_vencido_recomeca_a_contagem(self):
        codigos = [self._errar() for _ in range(10)]
        self.assertEqual(codigos[-1], 429)
        self.assertEqual(self._errar(), 429)
        self.agora[0] += login_lockout.DURACAO_BLOQUEIO + 1
        # Primeira falha depois do prazo volta a ser apenas senha errada
        self.assertEqual(self._errar(), 401)

    def test_falhas_fora_da_janela_nao_acumulam(self):
        for _ in range(9):
            self.assertEqual(self._errar(), 401)
        self.agora[0] += login_lockout.JANELA_FALHAS + 1
        self.assertEqual([self._errar() for _ in range(9)], [401] * 9)

    def test_sucesso_limpa_as_falhas(self):
        for _ in range(9):
            self._errar()
        with LIBERAR_LIMITE:
            ok = self.client.post("/api/v1/auth/login", json={"email": "b@example.com", "password": "senha123"})
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(self._errar(), 401)


class TestRegrasDeConta(unittest.TestCase):
    def test_matriz_de_email(self):
        casos = {
            "  Ana@Example.com\n": "ana@example.com",
            "ana@example.com\n": "ana@example.com",
            "a b@example.com": None,
            "ana@exa\nmple.com": None,
            "ana@example": None,
            "a@" + "b" * 250 + ".com": None,
        }
        for entrada, esperado in casos.items():
            with self.subTest(entrada=entrada):
                self.assertEqual(normalizar_email(entrada), esperado)

    def test_senha_conta_pontos_de_codigo(self):
        with self.assertRaises(ValueError):
            validar_senha_forte("\U0001F600" * 3)
        self.assertEqual(validar_senha_forte("\U0001F600" * 6), "\U0001F600" * 6)


def _dns_falso(mx=None, a=None):
    """Modulo dns sintetico: mx e a sao excecoes a levantar ou None para resposta valida"""
    excecoes = types.SimpleNamespace(Timeout=type("Timeout", (Exception,), {}))
    resolver = types.SimpleNamespace(
        NXDOMAIN=type("NXDOMAIN", (Exception,), {}),
        NoAnswer=type("NoAnswer", (Exception,), {}),
        NoNameservers=type("NoNameservers", (Exception,), {}),
    )

    def resolve(dominio, tipo, lifetime=None):
        erro = {"MX": mx, "A": a}[tipo]
        if erro:
            raise getattr(resolver, erro, None) or getattr(excecoes, erro)()
        return ["ok"]

    resolver.resolve = resolve
    raiz = types.ModuleType("dns")
    raiz.resolver = resolver
    raiz.exception = excecoes
    return {"dns": raiz, "dns.resolver": resolver, "dns.exception": excecoes}


class TestPoliticaDNS(unittest.TestCase):
    def _verificar(self, modulos):
        with mock.patch.dict(sys.modules, modulos):
            return email_validator_service.verificar_registro_mx_fail_open("a@exemplo.org")[0]

    def test_instabilidade_libera_em_qualquer_etapa(self):
        self.assertTrue(self._verificar(_dns_falso(mx="Timeout")))
        self.assertTrue(self._verificar(_dns_falso(mx="NoAnswer", a="Timeout")))
        self.assertTrue(self._verificar(_dns_falso(mx="NoNameservers")))

    def test_ausencia_comprovada_recusa(self):
        self.assertFalse(self._verificar(_dns_falso(mx="NXDOMAIN")))
        self.assertFalse(self._verificar(_dns_falso(mx="NoAnswer", a="NoAnswer")))

    def test_socket_distingue_nome_inexistente_de_falha_de_rede(self):
        sem_dns = {"dns": None, "dns.resolver": None, "dns.exception": None}
        inexistente = socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        with mock.patch("socket.getaddrinfo", side_effect=inexistente):
            self.assertFalse(self._verificar(sem_dns))
        instavel = socket.gaierror(socket.EAI_AGAIN, "Temporary failure in name resolution")
        with mock.patch("socket.getaddrinfo", side_effect=instavel):
            self.assertTrue(self._verificar(sem_dns))


class TestCooldownUniforme(_Base):
    def test_inexistente_pendente_e_confirmada_respondem_igual(self):
        _usuario("pendente@example.com", verificado=False)
        _usuario("confirmada@example.com", verificado=True)
        resultados = {}
        with mock.patch("app.api.routes.auth.verificar_email_dominio", mock.AsyncMock(return_value=(True, "OK")), create=True), \
                mock.patch("app.api.routes.auth.enviar_email_verificacao", mock.AsyncMock(return_value=True)), \
                LIBERAR_LIMITE:
            for email in ("ninguem@example.com", "pendente@example.com", "confirmada@example.com"):
                respostas = [self.client.post("/api/v1/auth/resend-verification", json={"email": email}) for _ in range(2)]
                resultados[email] = [(r.status_code, r.json()) for r in respostas]
        self.assertEqual(resultados["ninguem@example.com"], resultados["pendente@example.com"])
        self.assertEqual(resultados["ninguem@example.com"], resultados["confirmada@example.com"])
        self.assertEqual(resultados["ninguem@example.com"][1][0], 429)


class TestTemplateELogs(unittest.TestCase):
    def test_nome_da_aba_escapado_no_html(self):
        nome = '<img src=x onerror="alert(1)">'
        _, html, texto, _ = email_service._conteudo_conclusao(nome, 1, "t", None, "s")
        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)
        self.assertIn(nome, texto)

    def test_log_do_provedor_nao_guarda_email_completo(self):
        import asyncio
        from app.services import resend_service
        with mock.patch.object(settings, "RESEND_API_KEY", ""), \
                self.assertLogs("app.services.resend_service", level="INFO") as logs:
            asyncio.run(resend_service.enviar_email_resend_api("fulano.real@example.com", "x", "<p>x</p>"))
        self.assertTrue(logs.output)
        self.assertFalse(any("fulano.real@example.com" in linha for linha in logs.output))


if __name__ == "__main__":
    unittest.main()
