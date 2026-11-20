import functools
import ipaddress
import logging
import random
import time
from fastapi import Request, HTTPException, status
from sqlalchemy import text

logger = logging.getLogger(__name__)

_UPSERT = text(
    "INSERT INTO rate_limit_counters (key, count, reset_at) VALUES (:chave, 1, :reset) "
    "ON CONFLICT (key) DO UPDATE SET "
    "count = CASE WHEN rate_limit_counters.reset_at <= :agora THEN 1 ELSE rate_limit_counters.count + 1 END, "
    "reset_at = CASE WHEN rate_limit_counters.reset_at <= :agora THEN :reset ELSE rate_limit_counters.reset_at END "
    "RETURNING count"
)
_EXPURGO = text("DELETE FROM rate_limit_counters WHERE reset_at <= :agora")


@functools.lru_cache(maxsize=8)
def _parse_trusted_proxies(raw: str) -> tuple:
    redes = []
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        try:
            redes.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            logger.warning(f"TRUSTED_PROXIES: entrada invalida ignorada: {item}")
    return tuple(redes)


def _redes_confiaveis():
    from app.core.config import settings
    return _parse_trusted_proxies(settings.TRUSTED_PROXIES)


def get_client_ip(request: Request) -> str:
    """IP do cliente; X-Real-IP so vale quando a conexao vem de proxy confiavel"""
    origem = request.client.host if request.client else "unknown"
    real_ip = (request.headers.get("X-Real-IP") or "").strip()
    if not real_ip:
        return origem
    try:
        origem_ip = ipaddress.ip_address(origem)
        ipaddress.ip_address(real_ip)
    except ValueError:
        return origem
    if any(origem_ip in rede for rede in _redes_confiaveis()):
        return real_ip
    return origem


async def verificar_limite(chave: str, limite: int, janela: int) -> bool:
    """Incrementa o contador compartilhado e informa se a chave ainda esta dentro do limite"""
    from app.core.database import AsyncSessionLocal

    agora = time.time()
    try:
        async with AsyncSessionLocal() as db:
            result = await db.execute(_UPSERT, {"chave": chave, "reset": agora + janela, "agora": agora})
            contagem = result.scalar_one()
            if random.random() < 0.01:
                await db.execute(_EXPURGO, {"agora": agora})
            await db.commit()
    except Exception as e:
        # Sem banco a API nao atende de qualquer forma; nao bloquear por falha do contador
        logger.error(f"Rate limiter indisponivel para {chave}: {e}")
        return True
    return contagem <= limite


def rate_limiter(limite: int = 10, janela: int = 60):
    async def dependency(request: Request):
        ip = get_client_ip(request)
        scope = getattr(request, "scope", None)
        route = scope.get("route") if isinstance(scope, dict) else None
        path_key = getattr(route, "path", request.url.path)
        chave = f"rate_limit:{path_key}:{ip}"

        if not await verificar_limite(chave, limite, janela):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Request limit exceeded. Please try again later.",
            )

    return dependency
