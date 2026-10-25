"""Limiter compartilhado entre processos e IP apenas de proxy confiavel (I10)"""
import asyncio
import multiprocessing
import os
import sys
import unittest
from types import SimpleNamespace

from fastapi import HTTPException
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from app.main import app  # noqa: E402
from app.core import rate_limiter as rl  # noqa: E402


def _request(host, headers=None, path="/api/v1/x"):
    return SimpleNamespace(
        client=SimpleNamespace(host=host),
        headers=headers or {},
        url=SimpleNamespace(path=path),
    )


def _chamar_em_outro_processo(fila, n):
    # Processo separado com memoria propria, como cada worker do Uvicorn
    from app.core import rate_limiter as rl_filho
    dep = rl_filho.rate_limiter(limite=5, janela=60)
    aceitas = 0
    for _ in range(n):
        try:
            asyncio.run(dep(_request("203.0.113.9", path="/api/v1/compartilhado")))
            aceitas += 1
        except HTTPException:
            pass
    fila.put(aceitas)


class TestClientIp(unittest.TestCase):
    def test_cabecalho_ignorado_vindo_de_ip_publico(self):
        req = _request("203.0.113.7", {"X-Real-IP": "1.2.3.4"})
        self.assertEqual(rl.get_client_ip(req), "203.0.113.7")

    def test_cabecalho_aceito_vindo_do_proxy_privado(self):
        req = _request("172.18.0.5", {"X-Real-IP": "198.51.100.20"})
        self.assertEqual(rl.get_client_ip(req), "198.51.100.20")

    def test_cabecalho_invalido_do_proxy_cai_no_ip_da_conexao(self):
        req = _request("172.18.0.5", {"X-Real-IP": "nao-e-ip"})
        self.assertEqual(rl.get_client_ip(req), "172.18.0.5")

    def test_trocar_cabecalho_nao_cria_novo_bucket_para_cliente_direto(self):
        dep = rl.rate_limiter(limite=2, janela=60)
        asyncio.run(dep(_request("203.0.113.8", {"X-Real-IP": "1.1.1.1"})))
        asyncio.run(dep(_request("203.0.113.8", {"X-Real-IP": "2.2.2.2"})))
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(dep(_request("203.0.113.8", {"X-Real-IP": "3.3.3.3"})))
        self.assertEqual(ctx.exception.status_code, 429)


class TestSharedCounter(unittest.TestCase):
    def test_limite_vale_para_varios_processos(self):
        # spawn cria processos novos, como os workers do Uvicorn; fork herdaria threads do aiosqlite
        ctx = multiprocessing.get_context("spawn")
        fila = ctx.Queue()
        procs = [ctx.Process(target=_chamar_em_outro_processo, args=(fila, 3)) for _ in range(3)]
        for p in procs:
            p.start()
        for p in procs:
            p.join(30)
        aceitas = sum(fila.get(timeout=5) for _ in procs)
        self.assertEqual(aceitas, 5)

    def test_janela_expirada_reinicia(self):
        dep = rl.rate_limiter(limite=1, janela=1)
        req = _request("203.0.113.10", path="/api/v1/janela")
        asyncio.run(dep(req))
        with self.assertRaises(HTTPException):
            asyncio.run(dep(req))
        import time
        time.sleep(1.2)
        asyncio.run(dep(req))


class TestLoginLimit(unittest.TestCase):
    def test_login_limitado_a_5_por_minuto(self):
        client = TestClient(app)
        codigos = [
            client.post("/api/v1/auth/login", json={"email": f"x{i}@example.com", "password": "errada1"}).status_code
            for i in range(6)
        ]
        self.assertNotIn(429, codigos[:5])
        self.assertEqual(codigos[5], 429)


if __name__ == "__main__":
    unittest.main()
