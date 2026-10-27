"""Bloqueio de login por excesso de falhas, no contador compartilhado entre processos

Falhas contam dentro de uma janela; ao atingir o maximo a chave fica bloqueada pelo
periodo de bloqueio, contado da falha que bloqueou. Vencido o prazo a contagem recomeca
"""
import logging
import time

from sqlalchemy import text

from app.core.rate_limiter import _UPSERT

logger = logging.getLogger(__name__)

FALHAS_MAXIMAS = 10
JANELA_FALHAS = 900
DURACAO_BLOQUEIO = 900

_CONSULTA = text("SELECT count, reset_at FROM rate_limit_counters WHERE key = :chave")
_BLOQUEAR = text("UPDATE rate_limit_counters SET reset_at = :ate WHERE key = :chave")
_LIMPAR = text("DELETE FROM rate_limit_counters WHERE key = :chave")


def _chave(email: str, ip: str) -> str:
    return f"login_lock:{email.strip().lower()}:{ip}"


async def esta_bloqueado(email: str, ip: str) -> bool:
    from app.core.database import AsyncSessionLocal
    try:
        async with AsyncSessionLocal() as db:
            linha = (await db.execute(_CONSULTA, {"chave": _chave(email, ip)})).first()
    except Exception as e:
        logger.error(f"Bloqueio de login indisponivel: {e}")
        return False
    return bool(linha) and linha[0] >= FALHAS_MAXIMAS and linha[1] > time.time()


async def registrar_falha(email: str, ip: str) -> bool:
    """Conta a falha e devolve True se a chave acabou de ficar bloqueada"""
    from app.core.database import AsyncSessionLocal
    agora = time.time()
    chave = _chave(email, ip)
    try:
        async with AsyncSessionLocal() as db:
            contagem = (await db.execute(_UPSERT, {"chave": chave, "reset": agora + JANELA_FALHAS, "agora": agora})).scalar_one()
            if contagem >= FALHAS_MAXIMAS:
                await db.execute(_BLOQUEAR, {"chave": chave, "ate": agora + DURACAO_BLOQUEIO})
            await db.commit()
    except Exception as e:
        logger.error(f"Bloqueio de login indisponivel: {e}")
        return False
    return contagem >= FALHAS_MAXIMAS


async def limpar_falhas(email: str, ip: str) -> None:
    from app.core.database import AsyncSessionLocal
    try:
        async with AsyncSessionLocal() as db:
            await db.execute(_LIMPAR, {"chave": _chave(email, ip)})
            await db.commit()
    except Exception as e:
        logger.error(f"Bloqueio de login indisponivel: {e}")
