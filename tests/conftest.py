"""Isolamento comum da suite de testes

Carregado pelo pytest antes de qualquer arquivo de teste. Garante que a suite
nunca use o banco, o storage ou o segredo configurados no ambiente local e que
o ambiente definido por um arquivo de teste no import nao vaze para os outros
"""
import os
import sys
import tempfile

import pytest

# Banco, storage e segredo exclusivos desta execucao, definidos antes de importar o app
_TEST_ROOT = tempfile.mkdtemp(prefix="peptidelab_tests_")
os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{os.path.join(_TEST_ROOT, 'suite.db')}"
os.environ["TEST_STORAGE_PATH"] = os.path.join(_TEST_ROOT, "storage")
os.environ["JWT_SECRET"] = "suite-test-secret-not-for-production"
os.environ.pop("RESEND_API_KEY", None)
os.environ["ENVIRONMENT"] = "test"

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Os engines e o Settings sao criados aqui, uma unica vez, com os valores acima
from app.core.config import settings  # noqa: E402
from app.core.database import Base  # noqa: E402
from app.core.sync_database import sync_engine  # noqa: E402
import app.models  # noqa: E402,F401

# Servicos sincronos (worker, ESM, comparacao) usam o engine sincrono
Base.metadata.create_all(sync_engine)

_SETTINGS_SNAPSHOT = dict(vars(settings))
_BASE_ENV = dict(os.environ)
_MODULE_ENV = {}


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector):
    # Registra o ambiente que cada arquivo define ao ser importado e desfaz em seguida
    if not isinstance(collector, pytest.Module):
        return (yield)
    before = dict(os.environ)
    try:
        return (yield)
    finally:
        _MODULE_ENV[str(collector.path)] = dict(os.environ)
        os.environ.clear()
        os.environ.update(before)


@pytest.fixture(autouse=True)
def _no_dns_in_routes():
    # Cadastro e reenvio nao consultam DNS real; a politica de DNS tem testes proprios no servico
    from unittest import mock
    with mock.patch("app.api.routes.auth.verificar_email_dominio", mock.AsyncMock(return_value=(True, "OK"))):
        yield


@pytest.fixture(autouse=True)
def _isolated_environment(request):
    # Cada teste roda com o ambiente do proprio arquivo e devolve o estado anterior ao fim
    saved_env = dict(os.environ)
    module_env = _MODULE_ENV.get(str(request.node.path), _BASE_ENV)
    os.environ.clear()
    os.environ.update(module_env)
    # Contadores do rate limiter sao compartilhados no banco; cada teste comeca zerado
    with sync_engine.begin() as conn:
        conn.exec_driver_sql("DELETE FROM rate_limit_counters")
    yield
    os.environ.clear()
    os.environ.update(saved_env)
    for key, value in _SETTINGS_SNAPSHOT.items():
        setattr(settings, key, value)
