from datetime import datetime, timedelta, timezone
import uuid
import secrets
import jwt
import logging
from fastapi import APIRouter, Depends, HTTPException, status, Request
from fastapi.security import HTTPAuthorizationCredentials
from starlette.concurrency import run_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from app.core.database import get_db
from app.models.user import User
from app.models.session import Session
from app.models.password_reset import PasswordReset
from app.models.email_verification import EmailVerification
from app.schemas.user import (
    UserRegister,
    UserLogin,
    TokenResponse,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    ResendVerificationRequest,
    VerifyEmailRequest,
)
from app.core.config import settings
from app.auth.security import (
    DUMMY_PASSWORD_HASH,
    get_password_hash,
    verify_password,
    create_access_token,
    get_current_user_id,
    hash_token,
    JWT_SECRET,
    JWT_ALGORITHM,
    security,
)
from app.core.rate_limiter import rate_limiter, get_client_ip
from app.core.login_lockout import esta_bloqueado, registrar_falha, limpar_falhas
from app.services.email_validator_service import verificar_email_dominio
from app.services.email_usage_service import (
    verificar_cooldown_e_limite_diario,
    registrar_envio_rate_limit,
    travar_rate_limit_email,
    verificar_trava_cota,
    obter_uso_mensal_utc,
)
from app.services.email_service import enviar_email_verificacao, enviar_email_recuperacao

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Auth"])


async def _issue_email_verification(db: AsyncSession, user_id: uuid.UUID) -> str:
    agora_utc = datetime.now(timezone.utc)
    res = await db.execute(
        select(EmailVerification).where(
            EmailVerification.user_id == user_id,
            EmailVerification.used_at == None,
            EmailVerification.expires_at > agora_utc,
        )
    )
    verif = res.scalars().first()
    token_raw = secrets.token_urlsafe(32)
    expires_at = agora_utc + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS)
    if verif:
        verif.token_hash = hash_token(token_raw)
        verif.expires_at = expires_at
        db.add(verif)
    else:
        db.add(EmailVerification(token_hash=hash_token(token_raw), user_id=user_id, expires_at=expires_at))
    await db.commit()
    return token_raw


async def _create_user_session(db: AsyncSession, user_id: uuid.UUID, request: Request, ip_address: str) -> str:
    session_id = uuid.uuid4()
    token = create_access_token(data={"sub": str(user_id), "sid": str(session_id)})
    db.add(Session(
        id=session_id,
        token_hash=hash_token(token),
        user_id=user_id,
        expires_at=datetime.now(timezone.utc) + timedelta(days=1),
        user_agent=request.headers.get("user-agent"),
        ip_address=ip_address,
    ))
    await db.commit()
    return token

@router.post("/register", status_code=status.HTTP_201_CREATED, dependencies=[Depends(rate_limiter(limite=5, janela=3600))])
async def registrar_usuario(
    req: UserRegister,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    try:
        # 1. Validação prévia de e-mail (Formato + MX Fail-Open + Domínio Descartável)
        valido_mx, msg_mx = await verificar_email_dominio(req.email)
        if not valido_mx:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=msg_mx
            )

        # 2. Checagem da Cota Mensal (100% de travamento total)
        if settings.REQUIRE_EMAIL_VERIFICATION:
            ok_cota, msg_cota = await verificar_trava_cota(db, tipo_envio="register")
            if not ok_cota:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail=msg_cota
                )

        result = await db.execute(select(User).where(User.email == req.email))
        user_existente = result.scalars().first()
        if user_existente:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Email already registered"
            )

        hash_senha = await run_in_threadpool(get_password_hash, req.password)
        is_verified_default = not settings.REQUIRE_EMAIL_VERIFICATION
        novo_user = User(
            email=req.email,
            hashed_password=hash_senha,
            is_verified=is_verified_default
        )
        db.add(novo_user)
        await db.commit()
        await db.refresh(novo_user)

        if settings.REQUIRE_EMAIL_VERIFICATION:
            token_raw = await _issue_email_verification(db, novo_user.id)

            # Conta existe mesmo sem entrega; o reenvio continua disponivel e o cooldown nao e consumido
            email_enviado = await enviar_email_verificacao(db, novo_user.email, token_raw, reason="register")
            if email_enviado:
                await registrar_envio_rate_limit(db, novo_user.email)
            else:
                logger.warning(f"Conta {novo_user.id} criada sem entrega do e-mail de verificacao")

        resposta = {
            "id": str(novo_user.id),
            "email": novo_user.email,
            "role": novo_user.role,
            "is_verified": novo_user.is_verified,
        }
        if settings.REQUIRE_EMAIL_VERIFICATION:
            resposta["verification_email_sent"] = bool(email_enviado)

        # Auto-login apenas para conta ja verificada, com sessao persistida e revogavel
        if novo_user.is_verified:
            token = await _create_user_session(db, novo_user.id, request, get_client_ip(request))
            resposta["access_token"] = token
            resposta["token_type"] = "bearer"

        return resposta
    except HTTPException:
        raise
    except Exception as e:
        await db.rollback()
        logger.error(f"Erro no banco ao registrar usuario: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to register user. Please try again."
        )

@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limiter(limite=5, janela=60))])
async def login_usuario(
    req: UserLogin,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    ip = get_client_ip(request)

    if await esta_bloqueado(req.email, ip):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Account temporarily locked due to too many login attempts. Please try again in 15 minutes."
        )

    try:
        result = await db.execute(select(User).where(User.email == req.email))
        user = result.scalars().first()
    except Exception as e:
        logger.error(f"Erro ao consultar usuario no banco: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server error during login. Please try again."
        )

    password_ok = await run_in_threadpool(
        verify_password, req.password, user.hashed_password if user else DUMMY_PASSWORD_HASH
    )
    if not user or not password_ok:
        bloqueado = await registrar_falha(req.email, ip)
        if bloqueado:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Account temporarily locked due to too many login attempts. Please try again in 15 minutes."
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect email or password"
        )

    if settings.REQUIRE_EMAIL_VERIFICATION and not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account not verified. Please confirm your email."
        )

    await limpar_falhas(req.email, ip)

    try:
        # Reativar conta se estiver inativa ou deletada
        if user.deleted_at is not None or not user.active_status:
            user.deleted_at = None
            user.active_status = True
            db.add(user)
            await db.commit()
            await db.refresh(user)

        token = await _create_user_session(db, user.id, request, ip)
        return {"access_token": token, "token_type": "bearer"}
    except Exception as e:
        await db.rollback()
        logger.error(f"Erro no banco ao registrar sessao de login: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to create login session. Please try again."
        )

@router.delete("/account", status_code=200)
async def deletar_conta(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    agora = datetime.now(timezone.utc)
    user.deleted_at = agora
    user.active_status = False
    db.add(user)
    await db.execute(
        update(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None)).values(revoked_at=agora)
    )
    await db.execute(
        update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None)).values(used_at=agora)
    )
    await db.execute(
        update(EmailVerification).where(EmailVerification.user_id == user.id, EmailVerification.used_at.is_(None)).values(used_at=agora)
    )
    await db.commit()
    return {"message": "Account deactivated successfully"}

@router.post("/logout", status_code=200)
async def logout_usuario(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db)
):
    token = credentials.credentials
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        sid_uuid = uuid.UUID(str(payload.get("sid")))
    except (jwt.InvalidTokenError, ValueError):
        # Token sem sessao valida nao tem o que revogar
        return {"message": "Session ended successfully"}

    try:
        result = await db.execute(select(Session).where(Session.id == sid_uuid))
        sessao = result.scalars().first()
        if sessao and sessao.revoked_at is None:
            sessao.revoked_at = datetime.now(timezone.utc)
            db.add(sessao)
            await db.commit()
    except Exception as e:
        logger.error(f"Falha ao revogar sessao no logout: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Could not end session on the server. Please try again."
        )
    return {"message": "Session ended successfully"}

@router.post("/verify-email", status_code=200, dependencies=[Depends(rate_limiter(limite=10, janela=300))])
async def verificar_email(
    req: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db)
):
    if not req.token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Verification token not provided"
        )

    token_hash = hash_token(req.token)
    result = await db.execute(
        select(EmailVerification).where(EmailVerification.token_hash == token_hash).with_for_update()
    )
    verificacao = result.scalars().first()
    if not verificacao:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token"
        )

    expires_at_utc = verificacao.expires_at
    if expires_at_utc.tzinfo is None:
        expires_at_utc = expires_at_utc.replace(tzinfo=timezone.utc)

    if verificacao.used_at is not None or expires_at_utc < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired verification token"
        )

    res_user = await db.execute(select(User).where(User.id == verificacao.user_id))
    user = res_user.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Associated user not found"
        )

    verificacao.used_at = datetime.now(timezone.utc)
    user.is_verified = True
    db.add(verificacao)
    db.add(user)
    await db.commit()

    return {"message": "Email verified successfully!"}

@router.post("/resend-verification", status_code=200, dependencies=[Depends(rate_limiter(limite=10, janela=3600))])
async def reenviar_verificacao(
    req: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db)
):
    email_norm = req.email.strip().lower()

    # 1. Validação prévia (Formato + MX Fail-Open + Domínio Descartável)
    valido_mx, msg_mx = await verificar_email_dominio(email_norm)
    if not valido_mx:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg_mx
        )

    # 2. Cooldown de 60s e Limite Diário de 5 envios/24h por e-mail (Persistido no DB)
    await travar_rate_limit_email(db, email_norm)
    ok_rate, msg_rate = await verificar_cooldown_e_limite_diario(db, email_norm)
    if not ok_rate:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=msg_rate
        )

    # 3. Trava da Cota Mensal (95% - Bloqueio de Reenvio)
    ok_cota, msg_cota = await verificar_trava_cota(db, tipo_envio="resend")
    if not ok_cota:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=msg_cota
        )

    resposta_generica = {"message": "If an unverified account exists for this email, a new verification message will be sent."}

    # Cooldown e limite diario contam todo pedido aceito, antes de saber se a conta existe,
    # para que inexistente, pendente e confirmada respondam igual nas mesmas sequencias
    await registrar_envio_rate_limit(db, email_norm)

    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalars().first()
    if not user or user.is_verified:
        return resposta_generica

    token_raw = await _issue_email_verification(db, user.id)

    # Resposta igual em qualquer caso para nao revelar a conta
    if not await enviar_email_verificacao(db, user.email, token_raw, reason="resend"):
        logger.warning(f"Reenvio de verificacao nao entregue para a conta {user.id}")
    return resposta_generica

@router.post("/forgot-password", status_code=200, dependencies=[Depends(rate_limiter(limite=3, janela=300))])
async def solicitar_recuperacao(
    req: ForgotPasswordRequest,
    db: AsyncSession = Depends(get_db)
):
    email_norm = req.email.strip().lower()
    from app.core.rate_limiter import verificar_limite
    if not await verificar_limite(f"rate_limit:/forgot-password:email:{email_norm}", 3, 300):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Request limit exceeded. Please try again later."
        )

    resposta_generica = {"message": "If an account exists for this email, reset instructions will be sent."}

    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalars().first()
    if not user:
        logger.info("Forgot password requested for an address without account")
        return resposta_generica

    stmt = (
        update(PasswordReset)
        .where(PasswordReset.user_id == user.id, PasswordReset.used_at == None)
        .values(used_at=datetime.now(timezone.utc))
    )
    await db.execute(stmt)

    token_raw = secrets.token_urlsafe(32)
    token_hash = hash_token(token_raw)

    reset_rec = PasswordReset(
        token_hash=token_hash,
        user_id=user.id,
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=15)
    )
    db.add(reset_rec)
    await db.commit()
    logger.info(f"Forgot password token created for user: {user.id}")

    if not await enviar_email_recuperacao(db, user.email, token_raw):
        # Resposta generica preservada; o usuario pode pedir de novo
        logger.warning(f"E-mail de recuperacao nao entregue para a conta {user.id}")
    return resposta_generica

@router.get("/admin/email-usage", status_code=200)
async def obter_uso_email_admin(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    """
    Endpoint administrativo para consulta da cota mensal do Resend e estatísticas de uso em UTC.
    """
    result = await db.execute(select(User).where(User.id == user_id))
    user = result.scalars().first()
    if not user or user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access restricted to administrators"
        )

    uso_atual, inicio_mes = await obter_uso_mensal_utc(db)
    limite = settings.RESEND_MONTHLY_LIMIT
    pct = (uso_atual / limite * 100.0) if limite > 0 else 0.0

    return {
        "month_utc": inicio_mes.strftime("%Y-%m"),
        "sent_count": uso_atual,
        "monthly_limit": limite,
        "usage_percent": round(pct, 2),
        "thresholds": {
            "alert_80_percent": pct >= settings.RESEND_ALERT_THRESHOLD_PERCENT,
            "resend_block_95_percent": pct >= settings.RESEND_HARD_BLOCK_THRESHOLD_PERCENT,
            "hard_block_100_percent": uso_atual >= limite
        }
    }

@router.post("/reset-password", status_code=200, dependencies=[Depends(rate_limiter(limite=10, janela=300))])
async def redefinir_senha(
    req: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db)
):
    token_hash = hash_token(req.token)
    result = await db.execute(
        select(PasswordReset).where(PasswordReset.token_hash == token_hash).with_for_update()
    )
    reset_rec = result.scalars().first()
    if not reset_rec:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired token"
        )

    expires_at_utc = reset_rec.expires_at
    if expires_at_utc.tzinfo is None:
        expires_at_utc = expires_at_utc.replace(tzinfo=timezone.utc)
    if reset_rec.used_at is not None or expires_at_utc < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid or expired token"
        )

    result_user = await db.execute(select(User).where(User.id == reset_rec.user_id))
    user = result_user.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found"
        )

    agora = datetime.now(timezone.utc)
    reset_rec.used_at = agora
    user.hashed_password = await run_in_threadpool(get_password_hash, req.new_password)
    db.add(reset_rec)
    db.add(user)
    # Nova senha encerra todas as sessoes e invalida outros links de recuperacao pendentes
    await db.execute(
        update(Session).where(Session.user_id == user.id, Session.revoked_at.is_(None)).values(revoked_at=agora)
    )
    await db.execute(
        update(PasswordReset).where(PasswordReset.user_id == user.id, PasswordReset.used_at.is_(None)).values(used_at=agora)
    )
    await db.commit()

    return {"message": "Password reset successfully"}
