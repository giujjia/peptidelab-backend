import hashlib
import logging
from datetime import datetime, timedelta, timezone
from typing import Tuple, Dict, Any, Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func, delete, update, text

from app.core.config import settings
from app.models.email_log import EmailLog
from app.models.email_rate_limit import EmailRateLimit

logger = logging.getLogger(__name__)

# Estados de EmailLog: reservado antes do provedor, depois enviado, simulado, falhou ou bloqueado
RESERVADO = "reserved"
ENVIADO = "sent"
SIMULADO = "simulated"
FALHOU = "failed"
BLOQUEADO = "blocked"
# Consomem cota: envio aceito pelo provedor, reserva em curso e o legado success
STATUS_DE_USO = (ENVIADO, RESERVADO, "success")

def mascarar_email(email: str) -> str:
    if not email or "@" not in email:
        return "***"
    usuario, dominio = email.strip().lower().split("@", 1)
    if len(usuario) <= 2:
        usuario_mascarado = usuario[0] + "*"
    else:
        usuario_mascarado = usuario[:2] + "***"
    return f"{usuario_mascarado}@{dominio}"

def gerar_hash_email(email: str) -> str:
    return hashlib.sha256(email.strip().lower().encode()).hexdigest()

async def verificar_cooldown_e_limite_diario(db: AsyncSession, email: str) -> Tuple[bool, str]:
    email_hash = gerar_hash_email(email)
    agora = datetime.now(timezone.utc)

    # 1. Cooldown de 60 segundos
    key_cooldown = f"email_cooldown:{email_hash}"
    res_cd = await db.execute(select(EmailRateLimit).where(EmailRateLimit.key == key_cooldown))
    rec_cd = res_cd.scalars().first()

    if rec_cd:
        exp_cd = rec_cd.expires_at
        if exp_cd.tzinfo is None:
            exp_cd = exp_cd.replace(tzinfo=timezone.utc)
        if exp_cd > agora:
            tempo_restante = int((exp_cd - agora).total_seconds())
            if tempo_restante < 1:
                tempo_restante = 1
            return False, f"Aguarde {tempo_restante} segundos antes de solicitar novamente."

    # 2. Limite de 5 envios em 24h
    key_daily = f"email_daily:{email_hash}"
    res_daily = await db.execute(select(EmailRateLimit).where(EmailRateLimit.key == key_daily))
    rec_daily = res_daily.scalars().first()

    if rec_daily:
        exp_daily = rec_daily.expires_at
        if exp_daily.tzinfo is None:
            exp_daily = exp_daily.replace(tzinfo=timezone.utc)
        if exp_daily > agora:
            if rec_daily.count >= settings.EMAIL_RESEND_MAX_PER_DAY:
                return False, f"Limite diário de {settings.EMAIL_RESEND_MAX_PER_DAY} solicitações de reenvio para este e-mail atingido. Tente novamente em 24 horas."

    return True, "OK"

async def registrar_envio_rate_limit(db: AsyncSession, email: str):
    email_hash = gerar_hash_email(email)
    agora = datetime.now(timezone.utc)

    # Atualiza Cooldown (60s)
    key_cooldown = f"email_cooldown:{email_hash}"
    exp_cooldown = agora + timedelta(seconds=settings.EMAIL_RESEND_COOLDOWN_SECONDS)
    res_cd = await db.execute(select(EmailRateLimit).where(EmailRateLimit.key == key_cooldown))
    rec_cd = res_cd.scalars().first()
    if rec_cd:
        rec_cd.last_sent_at = agora
        rec_cd.expires_at = exp_cooldown
        db.add(rec_cd)
    else:
        db.add(EmailRateLimit(key=key_cooldown, last_sent_at=agora, count=1, expires_at=exp_cooldown))

    # Atualiza Limite Diário (24h)
    key_daily = f"email_daily:{email_hash}"
    exp_daily = agora + timedelta(hours=24)
    res_daily = await db.execute(select(EmailRateLimit).where(EmailRateLimit.key == key_daily))
    rec_daily = res_daily.scalars().first()
    if rec_daily:
        exp_daily_check = rec_daily.expires_at
        if exp_daily_check.tzinfo is None:
            exp_daily_check = exp_daily_check.replace(tzinfo=timezone.utc)
        if exp_daily_check > agora:
            rec_daily.count += 1
            rec_daily.last_sent_at = agora
            db.add(rec_daily)
        else:
            rec_daily.count = 1
            rec_daily.last_sent_at = agora
            rec_daily.expires_at = exp_daily
            db.add(rec_daily)
    else:
        db.add(EmailRateLimit(key=key_daily, last_sent_at=agora, count=1, expires_at=exp_daily))

    await db.commit()

async def obter_uso_mensal_utc(db: AsyncSession) -> Tuple[int, datetime]:
    agora = datetime.now(timezone.utc)
    inicio_mes_utc = datetime(agora.year, agora.month, 1, 0, 0, 0, tzinfo=timezone.utc)

    stmt = select(func.count(EmailLog.id)).where(
        EmailLog.created_at >= inicio_mes_utc,
        EmailLog.status.in_(STATUS_DE_USO)
    )
    res = await db.execute(stmt)
    total = res.scalar() or 0
    return total, inicio_mes_utc

async def verificar_trava_cota(db: AsyncSession, tipo_envio: str = "register") -> Tuple[bool, str]:
    uso_atual, inicio_mes = await obter_uso_mensal_utc(db)
    limite = settings.RESEND_MONTHLY_LIMIT
    pct = (uso_atual / limite) * 100.0 if limite > 0 else 0.0

    # 1. Trava 100% - Bloqueio Total
    if uso_atual >= limite:
        logger.error(f"CRITICAL: Cota mensal do Resend atingida ({uso_atual}/{limite} - 100%). Bloqueando envio para '{tipo_envio}'.")
        return False, "Não foi possível enviar o e-mail no momento, tente novamente mais tarde."

    # 2. Trava 95% - Bloqueio de Reenvio (Apenas 1º cadastro permitido)
    if pct >= settings.RESEND_HARD_BLOCK_THRESHOLD_PERCENT and tipo_envio == "resend":
        logger.warning(f"HIGH: Cota mensal do Resend em {pct:.1f}% ({uso_atual}/{limite}). Reenvios bloqueados.")
        return False, "Não foi possível processar o reenvio de e-mail no momento. Tente novamente mais tarde."

    # 3. Alerta 80%
    if pct >= settings.RESEND_ALERT_THRESHOLD_PERCENT:
        logger.critical(f"ALERT: Cota mensal do Resend em {pct:.1f}% ({uso_atual}/{limite} e-mails enviados no mês).")

    return True, "OK"

async def registrar_log_envio(
    db: AsyncSession,
    email: str,
    reason: str,
    status: str,
    provider: str = "resend"
):
    email_mascarado = mascarar_email(email)
    email_hash = gerar_hash_email(email)

    log_entry = EmailLog(
        masked_email=email_mascarado,
        recipient_hash=email_hash,
        reason=reason,
        status=status,
        provider=provider
    )
    db.add(log_entry)
    await db.commit()

    uso_total, _ = await obter_uso_mensal_utc(db)
    logger.info(f"[EMAIL AUDIT] Status={status} | Reason={reason} | To={email_mascarado} | Provider={provider} | UsoMensal={uso_total}/{settings.RESEND_MONTHLY_LIMIT}")


def _inicio_mes_utc() -> datetime:
    agora = datetime.now(timezone.utc)
    return datetime(agora.year, agora.month, 1, tzinfo=timezone.utc)


def _motivo_bloqueio(uso: int, tipo_envio: str) -> Optional[str]:
    limite = settings.RESEND_MONTHLY_LIMIT
    pct = (uso / limite) * 100.0 if limite > 0 else 0.0
    if uso >= limite:
        return f"cota mensal atingida ({uso}/{limite})"
    if pct >= settings.RESEND_HARD_BLOCK_THRESHOLD_PERCENT and tipo_envio == "resend":
        return f"reenvios bloqueados com cota em {pct:.1f}%"
    if pct >= settings.RESEND_ALERT_THRESHOLD_PERCENT:
        logger.critical(f"ALERT: Cota mensal do Resend em {pct:.1f}% ({uso}/{limite} e-mails enviados no mês).")
    return None


def reservar_envio(session, email: str, reason: str, provider: str, tipo_envio: str):
    """Reserva uma unidade da cota antes de chamar o provedor; devolve o id do log ou None se bloqueado

    Recebe Session sincrona. No PostgreSQL a contagem e a reserva ficam sob a mesma trava
    """
    if session.bind.dialect.name == "postgresql":
        session.execute(text("SELECT pg_advisory_xact_lock(hashtext('email_quota'))"))
    uso = session.execute(select(func.count(EmailLog.id)).where(
        EmailLog.created_at >= _inicio_mes_utc(),
        EmailLog.status.in_(STATUS_DE_USO)
    )).scalar() or 0
    motivo = _motivo_bloqueio(uso, tipo_envio) if provider == "resend" else None
    log = EmailLog(
        masked_email=mascarar_email(email),
        recipient_hash=gerar_hash_email(email),
        reason=reason,
        status=BLOQUEADO if motivo else RESERVADO,
        provider=provider,
    )
    session.add(log)
    session.commit()
    if motivo:
        logger.error(f"[EMAIL AUDIT] Envio bloqueado: {motivo} | Reason={reason} | To={log.masked_email}")
        return None
    return log.id


def finalizar_envio(session, log_id, status: str) -> None:
    """Registra o desfecho do envio reservado"""
    session.execute(update(EmailLog).where(EmailLog.id == log_id).values(status=status))
    session.commit()
