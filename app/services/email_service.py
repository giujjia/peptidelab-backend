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
    reason: str = "general",
    idempotency_key: Optional[str] = None
) -> bool:
    """
    Serviço centralizado de envio de e-mails transacionais utilizando Resend API.
    Registra auditoria no banco de dados.
    """
    provider = "resend" if settings.RESEND_API_KEY else "mock"
    sucesso = await enviar_email_resend_api(
        destinatario=destinatario,
        assunto=assunto,
        html_content=html_content,
        text_content=text_content,
        idempotency_key=idempotency_key
    )

    status_log = "success" if sucesso else "failed"
    await registrar_log_envio(db, destinatario, reason=reason, status=status_log, provider=provider)

    return sucesso

async def enviar_email_verificacao(db: AsyncSession, destinatario: str, token: str, reason: str = "register") -> bool:
    link = f"{settings.FRONTEND_URL}/verify-email?token={token}"
    assunto = "Confirm your email address — PeptideLab"

    text_content = (
        f"Hello,\n\n"
        f"Your account on PeptideLab was created successfully.\n"
        f"Please confirm your email address by visiting the link below:\n\n"
        f"{link}\n\n"
        f"This link is valid for {settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS} hours. If you did not create this account, you can safely ignore this message."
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
            <h2 style="color: #1a1540; margin-top: 0;">Email Confirmation</h2>
            <p>Hello,</p>
            <p>Your account on <strong>PeptideLab</strong> was created successfully. To activate it and access the platform, please confirm your email address by clicking the button below:</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Confirm My Email</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">This link is valid for {settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS} hours. If you did not create an account on PeptideLab, you can safely ignore this email.</p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(db, destinatario, assunto, html_content, text_content, reason=reason)

async def enviar_email_recuperacao(db: AsyncSession, destinatario: str, token: str) -> bool:
    link = f"{settings.FRONTEND_URL}/reset-password?token={token}"
    assunto = "Password Reset — PeptideLab"

    text_content = (
        f"Hello,\n\n"
        f"We received a request to reset the password for your PeptideLab account.\n"
        f"To set a new password, visit the link below:\n\n"
        f"{link}\n\n"
        f"This link is valid for 15 minutes. If you did not request a password reset, no action is required."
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
            <h2 style="color: #1a1540; margin-top: 0;">Password Reset</h2>
            <p>Hello,</p>
            <p>We received a request to reset the password for your <strong>PeptideLab</strong> account. Click the button below to set a new password:</p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Reset My Password</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">This link is valid for 15 minutes. If you did not request a password reset, your password will remain unchanged.</p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(db, destinatario, assunto, html_content, text_content, reason="password_reset")


def _exec_sync(coro):
    """Executa corrotina assíncrona de forma segura a partir de contexto síncrono"""
    import asyncio
    try:
        loop = asyncio.get_event_loop()
    except RuntimeError:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

    if loop.is_running():
        import concurrent.futures
        with concurrent.futures.ThreadPoolExecutor() as pool:
            return pool.submit(asyncio.run, coro).result()
    else:
        return loop.run_until_complete(coro)


async def enviar_email_conclusao_task(
    db: AsyncSession,
    destinatario: str,
    sheet_name: str,
    total_linhas: int,
    task_id: Optional[str] = None,
    job_id: Optional[str] = None
) -> bool:
    link = f"{settings.FRONTEND_URL}/analysis" + (f"?job_id={job_id}" if job_id else "")
    assunto = f"ESM-1v Analysis Completed ({sheet_name}) — PeptideLab"
    idempotency_key = f"peptidelab-esm-{task_id}-done" if task_id else None

    text_content = (
        f"Hello,\n\n"
        f"ESM-1v score calculations for dataset '{sheet_name}' have completed successfully.\n"
        f"Total mutations processed: {total_linhas}\n\n"
        f"You can view and download your results by visiting the link below:\n"
        f"{link}\n\n"
        f"Please note: Analytical sessions have a temporary retention period (30 minutes of idle time). "
        f"We recommend accessing and exporting your results promptly.\n\n"
        f"Best regards,\nPeptideLab Team"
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
            <h2 style="color: #1a1540; margin-top: 0;">Analysis Completed</h2>
            <p>Hello,</p>
            <p>The <strong>ESM-1v</strong> pathogenicity scoring for dataset <strong>{sheet_name}</strong> has finished successfully.</p>
            <p style="background-color: #f8fafc; padding: 12px; border-radius: 6px; border: 1px solid #e2e8f0;">
                📊 <strong>Total mutations processed:</strong> {total_linhas}
            </p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">View Results on PeptideLab</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 12px; color: #94a3b8; border-top: 1px solid #e2e8f0; padding-top: 12px; margin-top: 24px;">
                ⚠️ <em>Notice: Analytical sessions are temporary (30-minute idle retention). We recommend accessing and exporting your results promptly.</em>
            </p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(
        db, destinatario, assunto, html_content, text_content,
        reason="task_completion", idempotency_key=idempotency_key
    )


def enviar_email_conclusao_task_sync(
    destinatario: str,
    sheet_name: str,
    total_linhas: int,
    task_id: Optional[str] = None,
    job_id: Optional[str] = None
) -> bool:
    """Synchronous wrapper for safe invocation from worker thread with idempotency"""
    link = f"{settings.FRONTEND_URL}/analysis" + (f"?job_id={job_id}" if job_id else "")
    assunto = f"ESM-1v Analysis Completed ({sheet_name}) — PeptideLab"
    idempotency_key = f"peptidelab-esm-{task_id}-done" if task_id else None

    text_content = (
        f"Hello,\n\n"
        f"ESM-1v score calculations for dataset '{sheet_name}' have completed successfully.\n"
        f"Total mutations processed: {total_linhas}\n\n"
        f"You can view and download your results by visiting the link below:\n"
        f"{link}\n\n"
        f"Please note: Analytical sessions have a temporary retention period (30 minutes of idle time). "
        f"We recommend accessing and exporting your results promptly.\n\n"
        f"Best regards,\nPeptideLab Team"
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
            <h2 style="color: #1a1540; margin-top: 0;">Analysis Completed</h2>
            <p>Hello,</p>
            <p>The <strong>ESM-1v</strong> pathogenicity scoring for dataset <strong>{sheet_name}</strong> has finished successfully.</p>
            <p style="background-color: #f8fafc; padding: 12px; border-radius: 6px; border: 1px solid #e2e8f0;">
                📊 <strong>Total mutations processed:</strong> {total_linhas}
            </p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">View Results on PeptideLab</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 12px; color: #94a3b8; border-top: 1px solid #e2e8f0; padding-top: 12px; margin-top: 24px;">
                ⚠️ <em>Notice: Analytical sessions are temporary (30-minute idle retention). We recommend accessing and exporting your results promptly.</em>
            </p>
        </div>
    </body>
    </html>
    """

    return _exec_sync(enviar_email_resend_api(
        destinatario, assunto, html_content, text_content, idempotency_key=idempotency_key
    ))


async def enviar_email_falha_task(
    db: AsyncSession,
    destinatario: str,
    sheet_name: str,
    task_id: Optional[str] = None,
    job_id: Optional[str] = None
) -> bool:
    link = f"{settings.FRONTEND_URL}/analysis" + (f"?job_id={job_id}" if job_id else "")
    assunto = f"ESM-1v Analysis Failed ({sheet_name}) — PeptideLab"
    idempotency_key = f"peptidelab-esm-{task_id}-error" if task_id else None

    text_content = (
        f"Hello,\n\n"
        f"The ESM-1v pathogenicity scoring for dataset '{sheet_name}' could not be completed.\n\n"
        f"Please access the PeptideLab application to check your dataset or restart the analysis:\n"
        f"{link}\n\n"
        f"If the issue persists, ensure your sequence data and column mappings are valid.\n\n"
        f"Best regards,\nPeptideLab Team"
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
            <h2 style="color: #c53030; margin-top: 0;">Analysis Unsuccessful</h2>
            <p>Hello,</p>
            <p>The <strong>ESM-1v</strong> pathogenicity scoring for dataset <strong>{sheet_name}</strong> could not be completed.</p>
            <p style="background-color: #fff5f5; padding: 12px; border-radius: 6px; border: 1px solid #fed7d7; color: #c53030;">
                The task encountered an error during execution and could not be finalized. No partial results were persisted.
            </p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Open PeptideLab</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">Please review your input columns and sequence data in the application and try running the analysis again.</p>
        </div>
    </body>
    </html>
    """

    return await enviar_email(
        db, destinatario, assunto, html_content, text_content,
        reason="task_failure", idempotency_key=idempotency_key
    )


def enviar_email_falha_task_sync(
    destinatario: str,
    sheet_name: str,
    task_id: Optional[str] = None,
    job_id: Optional[str] = None
) -> bool:
    """Synchronous wrapper for safe invocation from worker thread with idempotency"""
    link = f"{settings.FRONTEND_URL}/analysis" + (f"?job_id={job_id}" if job_id else "")
    assunto = f"ESM-1v Analysis Failed ({sheet_name}) — PeptideLab"
    idempotency_key = f"peptidelab-esm-{task_id}-error" if task_id else None

    text_content = (
        f"Hello,\n\n"
        f"The ESM-1v pathogenicity scoring for dataset '{sheet_name}' could not be completed.\n\n"
        f"Please access the PeptideLab application to check your dataset or restart the analysis:\n"
        f"{link}\n\n"
        f"If the issue persists, ensure your sequence data and column mappings are valid.\n\n"
        f"Best regards,\nPeptideLab Team"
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
            <h2 style="color: #c53030; margin-top: 0;">Analysis Unsuccessful</h2>
            <p>Hello,</p>
            <p>The <strong>ESM-1v</strong> pathogenicity scoring for dataset <strong>{sheet_name}</strong> could not be completed.</p>
            <p style="background-color: #fff5f5; padding: 12px; border-radius: 6px; border: 1px solid #fed7d7; color: #c53030;">
                The task encountered an error during execution and could not be finalized. No partial results were persisted.
            </p>
            <div style="text-align: center; margin: 30px 0;">
                <a href="{link}" style="background-color: #5248A2; color: #ffffff; padding: 12px 24px; text-decoration: none; border-radius: 6px; font-weight: bold; display: inline-block;">Open PeptideLab</a>
            </div>
            <p style="font-size: 13px; color: #64748b;">Or copy and paste the following link into your browser:<br><a href="{link}" style="color: #5248A2;">{link}</a></p>
            <p style="font-size: 13px; color: #64748b;">Please review your input columns and sequence data in the application and try running the analysis again.</p>
        </div>
    </body>
    </html>
    """

    return _exec_sync(enviar_email_resend_api(
        destinatario, assunto, html_content, text_content, idempotency_key=idempotency_key
    ))
