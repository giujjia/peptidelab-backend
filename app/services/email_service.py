import logging
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.services.resend_service import enviar_email_resend_api
from app.services.email_usage_service import registrar_log_envio

logger = logging.getLogger(__name__)

async def enviar_email(
    db: AsyncSession,
    destinatario: str,
    assunto: str,
    html_content: str,
    text_content: Optional[str] = None,
    reason: str = "general"
) -> bool:
    """
    Serviço centralizado de envio de e-mails transacionais utilizando Resend API.
    Registra auditoria no banco de dados.
    """
    provider = "resend" if settings.RESEND_API_KEY else "mock"
    sucesso = await enviar_email_resend_api(destinatario, assunto, html_content, text_content)

    status_log = "success" if sucesso else "failed"
    await registrar_log_envio(db, destinatario, reason=reason, status=status_log, provider=provider)

    return sucesso

async def enviar_email_verificacao(db: AsyncSession, destinatario: str, token: str, reason: str = "register") -> bool:
    link = f"{settings.FRONTEND_URL}/verify-email?token={token}"
    assunto = "Confirme seu endereço de e-mail — PeptideLab"

    text_content = (
        f"Olá,\n\n"
        f"Sua conta no PeptideLab foi criada com sucesso.\n"
        f"Por favor, confirme seu endereço de e-mail acessando o link abaixo:\n\n"
        f"{link}\n\n"
        f"Este link é válido por {settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS} horas. Se você não solicitou esta conta, ignore esta mensagem."
    )

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
        <div style="background-color: #1a1540; padding: 20px; text-align: center; border-radius: 8px 8px 0 0;">
            <h1 style="color: #ffffff; margin: 0; font-size: 24px;">PeptideLab</h1>
        </div>
        <div style="border: 1px solid #e2e8f0; border-top: none; padding: 30px; border-radius: 0 0 8px 8px; background-color: #ffffff;">
            <h2 style="color: #1a1540; margin-top: 0;">Confirmação de E-mail</h2>
            <p>Olá,</p>
            <p>Sua conta no <strong>PeptideLab</strong> foi criada com sucesso. Para ativá-la e acessar a plataforma, confirme seu endereço de e-mail clicando no botão abaixo:</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Confirmar meu E-mail</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Ou copie e cole o seguinte link no seu navegador:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">Este link é válido por {settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS} horas. Se você não criou uma conta no PeptideLab, pode ignorar este e-mail com segurança.</p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(db, destinatario, assunto, html_content, text_content, reason=reason)

async def enviar_email_recuperacao(db: AsyncSession, destinatario: str, token: str) -> bool:
    link = f"{settings.FRONTEND_URL}/reset-password?token={token}"
    assunto = "Redefinição de Senha — PeptideLab"

    text_content = (
        f"Olá,\n\n"
        f"Recebemos uma solicitação para redefinir a senha da sua conta no PeptideLab.\n"
        f"Para cadastrar uma nova senha, acesse o link abaixo:\n\n"
        f"{link}\n\n"
        f"Este link é válido por 15 minutos. Se você não solicitou a alteração, nenhuma ação é necessária."
    )

    html_content = f"""
    <!DOCTYPE html>
    <html>
    <head><meta charset="utf-8"></head>
    <body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333; max-width: 600px; margin: 0 auto; padding: 20px;">
        <div style="background-color: #1a1540; padding: 20px; text-align: center; border-radius: 8px 8px 0 0;">
            <h1 style="color: #ffffff; margin: 0; font-size: 24px;">PeptideLab</h1>
        </div>
        <div style="border: 1px solid #e2e8f0; border-top: none; padding: 30px; border-radius: 0 0 8px 8px; background-color: #ffffff;">
            <h2 style="color: #1a1540; margin-top: 0;">Redefinição de Senha</h2>
            <p>Olá,</p>
            <p>Recebemos uma solicitação para redefinir a senha da sua conta no <strong>PeptideLab</strong>. Clique no botão abaixo para cadastrar uma nova senha:</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Redefinir Minha Senha</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Ou copie e cole o seguinte link no seu navegador:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">Este link é válido por 15 minutos. Se você não solicitou esta redefinição, sua senha permanecerá inalterada.</p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(db, destinatario, assunto, html_content, text_content, reason="password_reset")
