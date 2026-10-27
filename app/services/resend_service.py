import logging
import httpx
from typing import Optional
from fastapi import HTTPException, status
from app.core.config import settings
from app.services.email_usage_service import mascarar_email

logger = logging.getLogger(__name__)

RESEND_API_URL = "https://api.resend.com/emails"

async def enviar_email_resend_api(
    destinatario: str,
    assunto: str,
    html_content: str,
    text_content: Optional[str] = None,
    idempotency_key: Optional[str] = None
) -> bool:
    """
    Envia e-mail utilizando a API oficial do Resend via HTTP.
    Se RESEND_API_KEY estiver ausente:
      - Em ENVIRONMENT=production: Dispara erro 500 explícito.
      - Em ENVIRONMENT=development/test: Executa simulação segura no log.
    """
    api_key = settings.RESEND_API_KEY.strip()

    if not api_key:
        if settings.ENVIRONMENT.lower() == "production":
            logger.error(f"Falha de Infraestrutura: RESEND_API_KEY ausente em ambiente de produção (ENVIRONMENT={settings.ENVIRONMENT}).")
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Erro de configuração no servidor de e-mail em produção."
            )
        logger.info(f"[RESEND MOCK] Servidor sem API Key (ENV={settings.ENVIRONMENT}). E-mail para '{mascarar_email(destinatario)}' simulado com sucesso.")
        return True

    payload = {
        "from": settings.EMAILS_FROM,
        "to": [destinatario],
        "subject": assunto,
        "html": html_content,
    }
    if text_content:
        payload["text"] = text_content

    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json"
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.post(RESEND_API_URL, json=payload, headers=headers)
            if response.status_code in (200, 201):
                res_data = response.json()
                logger.info(f"E-mail enviado via Resend com sucesso para '{mascarar_email(destinatario)}'. Resend ID: {res_data.get('id')}")
                return True
            elif response.status_code == 429:
                logger.error(f"Erro 429 no Resend: Rate limit da API do Resend atingido ao enviar para '{mascarar_email(destinatario)}'.")
                return False
            else:
                logger.error(f"Erro na API Resend ({response.status_code}) ao enviar para '{mascarar_email(destinatario)}'. Detalhe: {response.text}")
                return False
    except Exception as e:
        logger.error(f"Exceção de rede/HTTP ao comunicar com Resend API para '{mascarar_email(destinatario)}': {e}")
        return False
