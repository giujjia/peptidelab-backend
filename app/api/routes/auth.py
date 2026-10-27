from datetime import datetime, timedelta, timezone
import os
import uuid
import hashlib
import secrets
import jwt
import logging
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status, Request, Query
from fastapi.security import HTTPAuthorizationCredentials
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
    UserResponse,
    ForgotPasswordRequest,
    ResetPasswordRequest,
    ResendVerificationRequest,
    VerifyEmailRequest,
)
from app.core.config import settings
from app.auth.security import get_password_hash, verify_password, create_access_token, get_current_user_id, JWT_SECRET, JWT_ALGORITHM, security
from app.core.rate_limiter import rate_limiter, get_client_ip
from app.services.email_validator_service import verificar_registro_mx_fail_open
from app.services.email_usage_service import (
    verificar_cooldown_e_limite_diario,
    registrar_envio_rate_limit,
    verificar_trava_cota,
    obter_uso_mensal_utc,
    mascarar_email,
)
from app.services.email_service import enviar_email_verificacao, enviar_email_recuperacao
import time
from threading import Lock

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Auth"])

@router.post("/register", status_code=status.HTTP_201_CREATED, dependencies=[Depends(rate_limiter(limite=5, janela=3600))])
async def registrar_usuario(
    req: UserRegister,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    try:
        # 1. Validação prévia de e-mail (Formato + MX Fail-Open + Domínio Descartável)
        valido_mx, msg_mx = verificar_registro_mx_fail_open(req.email)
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
                detail="Email ja cadastrado"
            )

        hash_senha = get_password_hash(req.password)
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
            # Idempotência: Verifica se já existe um token válido e não expirado
            agora_utc = datetime.now(timezone.utc)
            stmt_verif = select(EmailVerification).where(
                EmailVerification.user_id == novo_user.id,
                EmailVerification.used_at == None,
                EmailVerification.expires_at > agora_utc
            )
            res_v = await db.execute(stmt_verif)
            verif_existente = res_v.scalars().first()

            if verif_existente:
                token_raw = secrets.token_urlsafe(32)
                verif_existente.token_hash = hashlib.sha256(token_raw.encode()).hexdigest()
                verif_existente.expires_at = agora_utc + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS)
                db.add(verif_existente)
                await db.commit()
            else:
                token_raw = secrets.token_urlsafe(32)
                token_hash = hashlib.sha256(token_raw.encode()).hexdigest()
                reg_verificacao = EmailVerification(
                    token_hash=token_hash,
                    user_id=novo_user.id,
                    expires_at=agora_utc + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS)
                )
                db.add(reg_verificacao)
                await db.commit()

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
            session_id = uuid.uuid4()
            token = create_access_token(data={"sub": str(novo_user.id), "sid": str(session_id)})
            db.add(Session(
                id=session_id,
                token_hash=hashlib.sha256(token.encode()).hexdigest(),
                user_id=novo_user.id,
                expires_at=datetime.now(timezone.utc) + timedelta(days=1),
                user_agent=request.headers.get("user-agent"),
                ip_address=request.client.host if request.client else None
            ))
            await db.commit()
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
            detail="Falha ao registrar usuário. Tente novamente."
        )

tentativas_login = {}
lock_tentativas = Lock()

def registrar_falha_login(chave: str, limite: int = 10, janela_bloqueio: int = 900) -> bool:
    agora = time.time()
    with lock_tentativas:
        dados = tentativas_login.get(chave, {"count": 0, "locked_until": 0})
        if dados["locked_until"] > agora:
            return True
        dados["count"] += 1
        if dados["count"] >= limite:
            dados["locked_until"] = agora + janela_bloqueio
            tentativas_login[chave] = dados
            return True
        tentativas_login[chave] = dados
        return False

def resetar_falhas_login(chave: str):
    with lock_tentativas:
        tentativas_login.pop(chave, None)

def verificar_bloqueio_login(chave: str) -> bool:
    agora = time.time()
    with lock_tentativas:
        dados = tentativas_login.get(chave)
        if dados and dados["locked_until"] > agora:
            return True
        return False

@router.post("/login", response_model=TokenResponse, dependencies=[Depends(rate_limiter(limite=5, janela=60))])
async def login_usuario(
    req: UserLogin,
    request: Request,
    db: AsyncSession = Depends(get_db)
):
    ip = get_client_ip(request)
    chave_bloqueio = f"lock:{req.email}:{ip}"

    if verificar_bloqueio_login(chave_bloqueio):
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Conta temporariamente bloqueada por excesso de tentativas de login. Tente novamente em 15 minutos."
        )

    try:
        result = await db.execute(select(User).where(User.email == req.email))
        user = result.scalars().first()
    except Exception as e:
        logger.error(f"Erro ao consultar usuario no banco: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Erro no servidor durante o login. Tente novamente."
        )

    if not user or not verify_password(req.password, user.hashed_password):
        bloqueado = registrar_falha_login(chave_bloqueio)
        if bloqueado:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Conta temporariamente bloqueada por excesso de tentativas de login. Tente novamente em 15 minutos."
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Email ou senha incorretos"
        )

    if settings.REQUIRE_EMAIL_VERIFICATION and not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Conta não verificada. Por favor, confirme seu e-mail."
        )

    resetar_falhas_login(chave_bloqueio)

    try:
        # Reativar conta se estiver inativa ou deletada
        if user.deleted_at is not None or not user.active_status:
            user.deleted_at = None
            user.active_status = True
            db.add(user)
            await db.commit()
            await db.refresh(user)

        session_id = uuid.uuid4()
        token = create_access_token(data={"sub": str(user.id), "sid": str(session_id)})
        token_hash = hashlib.sha256(token.encode()).hexdigest()
        user_agent = request.headers.get("user-agent")
        ip_address = request.client.host if request.client else None

        nova_sessao = Session(
            id=session_id,
            token_hash=token_hash,
            user_id=user.id,
            expires_at=datetime.now(timezone.utc) + timedelta(days=1),
            user_agent=user_agent,
            ip_address=ip_address
        )
        db.add(nova_sessao)
        await db.commit()

        return {"access_token": token, "token_type": "bearer"}
    except Exception as e:
        await db.rollback()
        logger.error(f"Erro no banco ao registrar sessao de login: {e}", exc_info=True)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Falha na criação da sessão de login. Tente novamente."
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
            detail="Usuario nao encontrado"
        )

    user.deleted_at = datetime.now(timezone.utc)
    user.active_status = False
    db.add(user)
    await db.commit()
    return {"message": "Conta desativada com sucesso"}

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
        return {"message": "Sessao encerrada com sucesso"}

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
            detail="Nao foi possivel encerrar a sessao no servidor. Tente novamente."
        )
    return {"message": "Sessao encerrada com sucesso"}

@router.post("/logout/all", status_code=200)
async def logout_todas_sessoes(
    user_id: uuid.UUID = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db)
):
    stmt = (
        update(Session)
        .where(Session.user_id == user_id, Session.revoked_at == None)
        .values(revoked_at=datetime.now(timezone.utc))
    )
    await db.execute(stmt)
    await db.commit()
    return {"message": "Todas as sessoes revogadas com sucesso"}

@router.post("/verify-email", status_code=200)
async def verificar_email(
    req: VerifyEmailRequest,
    db: AsyncSession = Depends(get_db)
):
    if not req.token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token de verificação não informado"
        )

    token_hash = hashlib.sha256(req.token.encode()).hexdigest()
    result = await db.execute(
        select(EmailVerification).where(EmailVerification.token_hash == token_hash).with_for_update()
    )
    verificacao = result.scalars().first()
    if not verificacao:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token de verificação inválido ou expirado"
        )

    expires_at_utc = verificacao.expires_at
    if expires_at_utc.tzinfo is None:
        expires_at_utc = expires_at_utc.replace(tzinfo=timezone.utc)

    if verificacao.used_at is not None or expires_at_utc < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token de verificação inválido ou expirado"
        )

    res_user = await db.execute(select(User).where(User.id == verificacao.user_id))
    user = res_user.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Usuário associado não encontrado"
        )

    verificacao.used_at = datetime.now(timezone.utc)
    user.is_verified = True
    db.add(verificacao)
    db.add(user)
    await db.commit()

    return {"message": "E-mail verificado com sucesso!"}

@router.post("/resend-verification", status_code=200, dependencies=[Depends(rate_limiter(limite=10, janela=3600))])
async def reenviar_verificacao(
    req: ResendVerificationRequest,
    db: AsyncSession = Depends(get_db)
):
    email_norm = req.email.strip().lower()

    # 1. Validação prévia (Formato + MX Fail-Open + Domínio Descartável)
    valido_mx, msg_mx = verificar_registro_mx_fail_open(email_norm)
    if not valido_mx:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=msg_mx
        )

    # 2. Cooldown de 60s e Limite Diário de 5 envios/24h por e-mail (Persistido no DB)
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

    resposta_generica = {"message": "Se houver uma conta pendente de verificação associada a este e-mail, enviaremos uma nova mensagem."}

    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalars().first()
    if not user or user.is_verified:
        return resposta_generica

    # Idempotência: Se já houver token válido não expirado, reutilizar
    agora_utc = datetime.now(timezone.utc)
    stmt_token = select(EmailVerification).where(
        EmailVerification.user_id == user.id,
        EmailVerification.used_at == None,
        EmailVerification.expires_at > agora_utc
    )
    res_token = await db.execute(stmt_token)
    verif_existente = res_token.scalars().first()

    if verif_existente:
        token_raw = secrets.token_urlsafe(32)
        verif_existente.token_hash = hashlib.sha256(token_raw.encode()).hexdigest()
        verif_existente.expires_at = agora_utc + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS)
        db.add(verif_existente)
        await db.commit()
    else:
        token_raw = secrets.token_urlsafe(32)
        token_hash = hashlib.sha256(token_raw.encode()).hexdigest()
        reg_verificacao = EmailVerification(
            token_hash=token_hash,
            user_id=user.id,
            expires_at=agora_utc + timedelta(hours=settings.EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS)
        )
        db.add(reg_verificacao)
        await db.commit()

    # Resposta igual em qualquer caso para nao revelar a conta; falha nao consome o cooldown
    if await enviar_email_verificacao(db, user.email, token_raw, reason="resend"):
        await registrar_envio_rate_limit(db, user.email)
    else:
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

    resposta_generica = {"message": "Se houver uma conta associada a este e-mail, enviaremos as instruções de redefinição."}

    result = await db.execute(select(User).where(User.email == email_norm))
    user = result.scalars().first()
    if not user:
        logger.info(f"Forgot password requested for non-existent email: {req.email}")
        return resposta_generica

    stmt = (
        update(PasswordReset)
        .where(PasswordReset.user_id == user.id, PasswordReset.used_at == None)
        .values(used_at=datetime.now(timezone.utc))
    )
    await db.execute(stmt)

    token_raw = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token_raw.encode()).hexdigest()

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
            detail="Acesso restrito a administradores"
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

@router.post("/reset-password", status_code=200)
async def redefinir_senha(
    req: ResetPasswordRequest,
    db: AsyncSession = Depends(get_db)
):
    token_hash = hashlib.sha256(req.token.encode()).hexdigest()
    result = await db.execute(
        select(PasswordReset).where(PasswordReset.token_hash == token_hash).with_for_update()
    )
    reset_rec = result.scalars().first()
    if not reset_rec:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido ou expirado"
        )

    expires_at_utc = reset_rec.expires_at
    if expires_at_utc.tzinfo is None:
        expires_at_utc = expires_at_utc.replace(tzinfo=timezone.utc)
    if reset_rec.used_at is not None or expires_at_utc < datetime.now(timezone.utc):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Token invalido ou expirado"
        )

    result_user = await db.execute(select(User).where(User.id == reset_rec.user_id))
    user = result_user.scalars().first()
    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Usuario nao encontrado"
        )

    reset_rec.used_at = datetime.now(timezone.utc)
    user.hashed_password = get_password_hash(req.new_password)
    db.add(reset_rec)
    db.add(user)
    await db.commit()

    return {"message": "Senha redefinida com sucesso"}
