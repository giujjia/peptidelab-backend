"""Envio de e-mail auditado e com cota universal (I21, I48), notificacao retomavel (I22) e retorno tratado (I39)"""
import json
import os
import sys
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from unittest import mock

from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.core.config import settings  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.core.sync_database import SyncSessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app.models.async_task import AsyncTask  # noqa: E402
from app.models.email_log import EmailLog  # noqa: E402
from app.models.email_rate_limit import EmailRateLimit  # noqa: E402
from app.models.user import User  # noqa: E402
from app.services import email_service, esm_service  # noqa: E402
from app.services.email_usage_service import STATUS_DE_USO  # noqa: E402


def _logs():
    with SyncSessionLocal() as db:
        return [(l.reason, l.status, l.provider) for l in db.query(EmailLog).order_by(EmailLog.created_at).all()]


def _limpar():
    with SyncSessionLocal() as db:
        for model in (EmailLog, EmailRateLimit, AsyncTask, User):
            db.query(model).delete()
        db.commit()


class TestEnvioAuditado(unittest.TestCase):
    def setUp(self):
        _limpar()

    def test_simulado_auditado_e_fora_da_cota(self):
        with mock.patch.object(settings, "RESEND_API_KEY", ""):
            self.assertTrue(email_service.enviar_email_conclusao_task_sync("a@example.com", "s", 3, task_id="t"))
        self.assertEqual(_logs(), [("task_completion", "simulated", "mock")])
        self.assertNotIn("simulated", STATUS_DE_USO)

    def test_notificacao_do_worker_respeita_cota(self):
        with SyncSessionLocal() as db:
            for _ in range(2):
                db.add(EmailLog(masked_email="x", recipient_hash="h", reason="register", status="sent", provider="resend"))
            db.commit()
        provedor = mock.AsyncMock(return_value=True)
        with mock.patch.object(settings, "RESEND_API_KEY", "k"), \
                mock.patch.object(settings, "RESEND_MONTHLY_LIMIT", 2), \
                mock.patch.object(email_service, "enviar_email_resend_api", provedor):
            self.assertFalse(email_service.enviar_email_falha_task_sync("a@example.com", "s", task_id="t"))
        provedor.assert_not_called()
        self.assertEqual(_logs()[-1], ("task_failure", "blocked", "resend"))

    def test_envio_real_conta_na_cota(self):
        provedor = mock.AsyncMock(return_value=True)
        with mock.patch.object(settings, "RESEND_API_KEY", "k"), \
                mock.patch.object(email_service, "enviar_email_resend_api", provedor):
            self.assertTrue(email_service.enviar_email_conclusao_task_sync("a@example.com", "s", 1, task_id="t"))
        self.assertEqual(_logs(), [("task_completion", "sent", "resend")])

    def test_excecao_do_provedor_vira_falha_auditada(self):
        provedor = mock.AsyncMock(side_effect=HTTPException(status_code=500, detail="sem chave"))
        with mock.patch.object(settings, "RESEND_API_KEY", "k"), \
                mock.patch.object(email_service, "enviar_email_resend_api", provedor):
            self.assertFalse(email_service.enviar_email_conclusao_task_sync("a@example.com", "s", 1, task_id="t"))
        self.assertEqual(_logs(), [("task_completion", "failed", "resend")])

    def test_falha_ao_registrar_desfecho_nao_propaga_apos_envio(self):
        provedor = mock.AsyncMock(return_value=True)
        with mock.patch.object(settings, "RESEND_API_KEY", "k"), \
                mock.patch.object(email_service, "enviar_email_resend_api", provedor), \
                mock.patch.object(email_service, "finalizar_envio", side_effect=RuntimeError("commit falhou")):
            self.assertTrue(email_service.enviar_email_conclusao_task_sync("a@example.com", "s", 1, task_id="t"))
        # Reserva permanece e continua contando como uso
        self.assertEqual(_logs(), [("task_completion", "reserved", "resend")])

    def test_sem_reserva_nao_chama_provedor(self):
        provedor = mock.AsyncMock(return_value=True)
        with mock.patch.object(email_service, "enviar_email_resend_api", provedor), \
                mock.patch.object(email_service, "reservar_envio", side_effect=RuntimeError("db fora")):
            self.assertFalse(email_service.enviar_email_conclusao_task_sync("a@example.com", "s", 1, task_id="t"))
        provedor.assert_not_called()

    def test_link_reabre_sessao_e_informa_retencao(self):
        assunto, html, texto, chave = email_service._conteudo_conclusao("s", 1, "t", None, "sid-1")
        self.assertIn("/analysis?session_id=sid-1", texto)
        self.assertIn("24 hours", texto)
        self.assertIn("24 hours", html)
        self.assertNotIn("30 minutes", texto)


class TestEnvioAuditadoAsync(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        _limpar()

    async def test_auditoria_falha_depois_do_envio_nao_propaga(self):
        provedor = mock.AsyncMock(return_value=True)
        with mock.patch.object(settings, "RESEND_API_KEY", "k"), \
                mock.patch.object(email_service, "enviar_email_resend_api", provedor), \
                mock.patch.object(email_service, "finalizar_envio", side_effect=RuntimeError("commit falhou")), \
                mock.patch.object(email_service, "registrar_log_envio", side_effect=RuntimeError("commit falhou"),
                                  create=True):
            # Auditoria quebra depois do aceite do provedor, no caminho novo e no legado
            async with AsyncSessionLocal() as db:
                ok = await email_service.enviar_email(db, "a@example.com", "x", "<p>x</p>", reason="register")
        self.assertTrue(ok)
        provedor.assert_awaited_once()


class TestNotificacaoRetomavel(unittest.TestCase):
    def setUp(self):
        _limpar()
        self.envios = []
        self.patch = mock.patch.object(esm_service, "enviar_email_conclusao_task_sync",
                                       side_effect=lambda **kw: self.envios.append(kw) or True)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def _task(self, notificacao=None, minutos=10, status="done"):
        meta = {"notification": notificacao} if notificacao else None
        with SyncSessionLocal() as db:
            task = AsyncTask(id=str(uuid.uuid4()), task_type="esm", session_id="sid-9", status=status,
                             progress=7, finished_at=datetime.now(timezone.utc) - timedelta(minutes=minutos),
                             payload=json.dumps({"notify_email": True, "user_email": "a@example.com", "sheet_name": "s"}),
                             result_metadata=json.dumps(meta) if meta else None)
            db.add(task)
            db.commit()
            return task.id

    def _estado(self, tid):
        with SyncSessionLocal() as db:
            return json.loads(db.get(AsyncTask, tid).result_metadata)["notification"]

    def test_crash_antes_do_envio_e_retomado_uma_vez(self):
        tid = self._task()
        esm_service.retomar_notificacoes_pendentes()
        esm_service.retomar_notificacoes_pendentes()
        self.assertEqual(len(self.envios), 1)
        self.assertEqual(self.envios[0]["session_id"], "sid-9")
        self.assertEqual(self._estado(tid)["status"], "sent")

    def test_tarefa_recem_terminada_aguarda_o_envio_direto(self):
        self._task(minutos=0)
        esm_service.retomar_notificacoes_pendentes()
        self.assertEqual(self.envios, [])

    def test_envio_em_curso_nao_duplica_e_envio_travado_e_retomado(self):
        agora = datetime.now(timezone.utc)
        self._task({"status": "sending", "updated_at": agora.isoformat(), "attempts": 0})
        travada = self._task({"status": "sending", "updated_at": (agora - timedelta(minutes=30)).isoformat(), "attempts": 1})
        esm_service.retomar_notificacoes_pendentes()
        self.assertEqual(len(self.envios), 1)
        self.assertEqual(self._estado(travada)["attempts"], 2)

    def test_falhas_esgotadas_param_de_tentar(self):
        self._task({"status": "failed", "attempts": esm_service.NOTIF_MAX_TENTATIVAS})
        esm_service.retomar_notificacoes_pendentes()
        self.assertEqual(self.envios, [])

    def test_falha_anterior_e_retomada(self):
        tid = self._task({"status": "failed", "attempts": 2})
        esm_service.retomar_notificacoes_pendentes()
        self.assertEqual(len(self.envios), 1)
        self.assertEqual(self._estado(tid)["attempts"], 3)

    def test_troca_de_estado_condicional(self):
        tid = self._task({"status": "failed", "attempts": 1})
        with SyncSessionLocal() as db:
            texto = db.get(AsyncTask, tid).result_metadata
        self.assertIsNotNone(esm_service._trocar_estado_notificacao(tid, {"status": "sending"}, exigir_texto=texto))
        # Segundo processo com a leitura antiga perde a disputa
        self.assertIsNone(esm_service._trocar_estado_notificacao(tid, {"status": "sending"}, exigir_texto=texto))


class TestRetornoDoEnvioNasRotas(unittest.TestCase):
    def setUp(self):
        _limpar()
        self.client = TestClient(app)
        self.patch = mock.patch.object(settings, "REQUIRE_EMAIL_VERIFICATION", True)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def _cooldowns(self):
        with SyncSessionLocal() as db:
            return db.query(EmailRateLimit).count()

    def test_cadastro_com_email_nao_entregue(self):
        with mock.patch("app.api.routes.auth.enviar_email_verificacao", mock.AsyncMock(return_value=False)):
            resp = self.client.post("/api/v1/auth/register", json={"email": "novo@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertIs(resp.json()["verification_email_sent"], False)
        self.assertEqual(self._cooldowns(), 0)

    def test_cadastro_com_provedor_quebrado_nao_vira_500(self):
        provedor = mock.AsyncMock(side_effect=HTTPException(status_code=500, detail="sem chave"))
        with mock.patch.object(email_service, "enviar_email_resend_api", provedor):
            resp = self.client.post("/api/v1/auth/register", json={"email": "outro@example.com", "password": "senha123"})
        self.assertEqual(resp.status_code, 201, resp.text)
        self.assertIs(resp.json()["verification_email_sent"], False)

    def test_reenvio_nao_entregue_responde_igual_e_aplica_cooldown(self):
        # Politica do C14 (I49): o cooldown vale para todo pedido aceito, entregue ou nao
        with mock.patch("app.api.routes.auth.enviar_email_verificacao", mock.AsyncMock(return_value=False)):
            self.client.post("/api/v1/auth/register", json={"email": "r@example.com", "password": "senha123"})
            r1 = self.client.post("/api/v1/auth/resend-verification", json={"email": "r@example.com"})
            r2 = self.client.post("/api/v1/auth/resend-verification", json={"email": "r@example.com"})
        self.assertEqual((r1.status_code, r2.status_code), (200, 429))

    def test_cadastro_entregue_registra_cooldown(self):
        with mock.patch("app.api.routes.auth.enviar_email_verificacao", mock.AsyncMock(return_value=True)):
            resp = self.client.post("/api/v1/auth/register", json={"email": "ok@example.com", "password": "senha123"})
        self.assertIs(resp.json()["verification_email_sent"], True)
        self.assertEqual(self._cooldowns(), 2)


if __name__ == "__main__":
    unittest.main()
