import os
import logging
import time
import threading
from threading import Lock
from fastapi import Request, HTTPException, status

logger = logging.getLogger(__name__)
limites_memoria = {}
lock_memoria = Lock()

def get_client_ip(request: Request) -> str:
    real_ip = request.headers.get("X-Real-IP")
    if real_ip:
        return real_ip.strip()
    return request.client.host if request.client else "unknown"

def _limpeza_periodica(intervalo: int = 300) -> None:
    """Thread em background para expurgar chaves expiradas periodicamente"""
    while True:
        time.sleep(intervalo)
        agora = time.time()
        with lock_memoria:
            chaves_expiradas = [k for k, v in limites_memoria.items() if v["reset_at"] < agora]
            for k in chaves_expiradas:
                limites_memoria.pop(k, None)

# Inicia thread de expurgo em background
thread_limpeza = threading.Thread(target=_limpeza_periodica, daemon=True)
thread_limpeza.start()

def verificar_limite_memoria(chave: str, limite: int, janela: int) -> bool:
    agora = time.time()
    with lock_memoria:
        if chave not in limites_memoria:
            limites_memoria[chave] = {
                "count": 1,
                "reset_at": agora + janela
            }
            return True

        dados = limites_memoria[chave]
        if dados["reset_at"] < agora:
            limites_memoria[chave] = {
                "count": 1,
                "reset_at": agora + janela
            }
            return True

        dados["count"] += 1
        return dados["count"] <= limite

def rate_limiter(limite: int = 10, janela: int = 60):
    async def dependency(request: Request):
        ip = get_client_ip(request)
        chave = f"rate_limit:{request.url.path}:{ip}"

        if not verificar_limite_memoria(chave, limite, janela):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Request limit exceeded. Please try again later.",
            )

    return dependency
