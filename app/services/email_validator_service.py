import re
import logging
from typing import Tuple

logger = logging.getLogger(__name__)

RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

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
    if not email or not isinstance(email, str):
        return False
    return bool(RE_EMAIL.match(email.strip().lower()))

def e_dominio_descartavel(email: str) -> bool:
    try:
        partes = email.strip().lower().split("@")
        if len(partes) != 2:
            return True
        dominio = partes[1]
        return dominio in DOMINIOS_DESCARTAVEIS
    except Exception:
        return True

def verificar_registro_mx_fail_open(email: str) -> Tuple[bool, str]:
    """
    Verifica o formato e o registro MX do domínio do e-mail.
    Estratégia Fail-Open: Se o teste de DNS falhar por timeout ou erro de rede,
    permite o envio (retorna True) para não bloquear usuários legítimos por instabilidade de DNS.
    """
    if not validar_formato_email(email):
        return False, "Formato de e-mail inválido."

    if e_dominio_descartavel(email):
        return False, "Domínios de e-mail temporários/descartáveis não são permitidos."

    dominio = email.strip().lower().split("@")[1]

    try:
        import dns.resolver
        try:
            res = dns.resolver.resolve(dominio, "MX", lifetime=3.0)
            if not res:
                return False, f"O domínio '{dominio}' não possui servidores de e-mail (MX) válidos."
            return True, "OK"
        except dns.resolver.NXDOMAIN:
            return False, f"O domínio '{dominio}' não existe."
        except dns.resolver.NoAnswer:
            # Tenta registro A como fallback de e-mail
            try:
                dns.resolver.resolve(dominio, "A", lifetime=3.0)
                return True, "OK (Host A existente)"
            except Exception:
                return False, f"O domínio '{dominio}' não possui registros MX ou A válidos."
        except Exception as e:
            logger.warning(f"DNS MX Lookup timeout/erro para domínio '{dominio}' ({e}). Atuando em Fail-Open.")
            return True, "OK (Fail-Open por timeout DNS)"
    except ImportError:
        # Fallback usando socket standard library se dnspython não estiver instalado
        import socket
        try:
            socket.gethostbyname(dominio)
            return True, "OK (Socket Fallback)"
        except Exception as e:
            logger.warning(f"Socket lookup falhou para domínio '{dominio}' ({e}). Atuando em Fail-Open.")
            return True, "OK (Fail-Open por erro Socket)"
