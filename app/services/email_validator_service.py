import logging
import socket
from typing import Tuple

from app.schemas.user import normalizar_email

logger = logging.getLogger(__name__)


DOMINIOS_DESCARTAVEIS = {
    "mailinator.com",
    "tempmail.com",
    "temp-mail.org",
    "guerrillamail.com",
    "10minutemail.com",
    "trashmail.com",
    "dispostable.com",
    "yopmail.com",
    "getnada.com",
    "throwawaymail.com",
    "sharklasers.com",
    "maildrop.cc",
    "binkmail.com",
}

def validar_formato_email(email: str) -> bool:
    return normalizar_email(email) is not None

def e_dominio_descartavel(email: str) -> bool:
    try:
        partes = email.strip().lower().split("@")
        if len(partes) != 2:
            return True
        dominio = partes[1]
        return dominio in DOMINIOS_DESCARTAVEIS
    except Exception:
        return True

class _DominioInexistente(Exception):
    """Resposta autoritativa de que o dominio nao recebe e-mail"""


def _consultar_dns(dominio: str) -> None:
    """Levanta _DominioInexistente so com prova de ausencia; instabilidade retorna sem erro"""
    try:
        import dns.resolver
        import dns.exception
    except ImportError:
        _consultar_socket(dominio)
        return

    try:
        dns.resolver.resolve(dominio, "MX", lifetime=3.0)
        return
    except dns.resolver.NXDOMAIN:
        raise _DominioInexistente(f"O domínio '{dominio}' não existe.")
    except dns.resolver.NoAnswer:
        pass
    except (dns.exception.Timeout, dns.resolver.NoNameservers, OSError) as e:
        logger.warning(f"DNS MX instavel para '{dominio}' ({e}). Fail-open.")
        return

    # Sem MX, o registro A tambem serve para entrega; mesma politica de instabilidade
    try:
        dns.resolver.resolve(dominio, "A", lifetime=3.0)
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        raise _DominioInexistente(f"O domínio '{dominio}' não possui registros MX ou A válidos.")
    except (dns.exception.Timeout, dns.resolver.NoNameservers, OSError) as e:
        logger.warning(f"DNS A instavel para '{dominio}' ({e}). Fail-open.")


# Codigos do getaddrinfo que significam nome inexistente, e nao falha de rede
_SOCKET_INEXISTENTE = {getattr(socket, n) for n in ("EAI_NONAME", "EAI_NODATA") if hasattr(socket, n)}


def _consultar_socket(dominio: str) -> None:
    try:
        socket.getaddrinfo(dominio, None)
    except socket.gaierror as e:
        if e.errno in _SOCKET_INEXISTENTE:
            raise _DominioInexistente(f"O domínio '{dominio}' não existe.")
        logger.warning(f"Socket lookup instavel para '{dominio}' ({e}). Fail-open.")
    except OSError as e:
        logger.warning(f"Socket lookup instavel para '{dominio}' ({e}). Fail-open.")


def verificar_registro_mx_fail_open(email: str) -> Tuple[bool, str]:
    """
    Verifica formato, dominio descartavel e existencia do dominio.
    Recusa apenas com prova de ausencia (NXDOMAIN, sem MX nem A, nome inexistente no socket);
    timeout ou erro de rede liberam, igualmente em MX, A e socket
    """
    if not validar_formato_email(email):
        return False, "Formato de e-mail inválido."

    if e_dominio_descartavel(email):
        return False, "Domínios de e-mail temporários/descartáveis não são permitidos."

    dominio = normalizar_email(email).split("@")[1]
    try:
        _consultar_dns(dominio)
    except _DominioInexistente as e:
        return False, str(e)
    except Exception as e:
        # Erro inesperado da biblioteca conta como instabilidade
        logger.warning(f"Verificacao DNS falhou para '{dominio}' ({e}). Fail-open.")
    return True, "OK"


async def verificar_email_dominio(email: str) -> Tuple[bool, str]:
    """Mesma verificacao fora do event loop, para nao travar as rotas async durante o DNS"""
    from starlette.concurrency import run_in_threadpool
    return await run_in_threadpool(verificar_registro_mx_fail_open, email)
