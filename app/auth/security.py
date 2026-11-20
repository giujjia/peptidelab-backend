import os
import uuid
import secrets
import hashlib
import jwt
from datetime import datetime, timedelta, timezone
from typing import Optional
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.core.database import get_db
from app.models.user import User
from sqlalchemy import select

security = HTTPBearer()
JWT_ALGORITHM = "HS256"
JWT_SECRET = settings.JWT_SECRET

def get_password_hash(password: str) -> str:
    salt = os.urandom(16)
    db_hash = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 100000)
    return f"{salt.hex()}${db_hash.hex()}"

DUMMY_PASSWORD_HASH = get_password_hash("peptidelab-dummy-password-timing-pad")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        parts = hashed_password.split("$")
        if len(parts) != 2:
            return False
        salt = bytes.fromhex(parts[0])
        original_hash = bytes.fromhex(parts[1])
        new_hash = hashlib.pbkdf2_hmac("sha256", plain_password.encode(), salt, 100000)
        return secrets.compare_digest(original_hash, new_hash)
    except Exception:
        return False

def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    to_encode = data.copy()
    if expires_delta:
        expire = datetime.now(timezone.utc) + expires_delta
    else:
        expire = datetime.now(timezone.utc) + timedelta(days=1)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, JWT_SECRET, algorithm=JWT_ALGORITHM)
    return encoded_jwt

def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _nao_autorizado(detalhe: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detalhe,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _usuario_do_token(token: str, db: AsyncSession) -> User:
    """Valida token e sessao persistida e retorna o usuario ativo

    Mesma regra para rotas obrigatorias e opcionais: o token precisa ter sid de
    uma sessao existente, do mesmo usuario, com o mesmo hash, nao revogada e
    nao expirada. Falhas de banco propagam em vez de virar visitante
    """
    from app.models.session import Session

    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise _nao_autorizado("Token expired")
    except jwt.InvalidTokenError:
        raise _nao_autorizado("Invalid token")

    try:
        user_uuid = uuid.UUID(str(payload.get("sub")))
        sid_uuid = uuid.UUID(str(payload.get("sid")))
    except ValueError:
        raise _nao_autorizado("Invalid token: missing sub or sid")

    res_session = await db.execute(select(Session).where(Session.id == sid_uuid))
    sessao_rec = res_session.scalars().first()
    if (
        sessao_rec is None
        or sessao_rec.user_id != user_uuid
        or not secrets.compare_digest(sessao_rec.token_hash, hash_token(token))
    ):
        raise _nao_autorizado("Invalid session")
    if sessao_rec.revoked_at is not None:
        raise _nao_autorizado("Session revoked")
    expira = sessao_rec.expires_at
    if expira.tzinfo is None:
        expira = expira.replace(tzinfo=timezone.utc)
    if expira <= datetime.now(timezone.utc):
        raise _nao_autorizado("Session expired")

    result = await db.execute(select(User).where(User.id == user_uuid))
    user = result.scalars().first()
    if not user or not user.active_status or user.deleted_at is not None:
        raise _nao_autorizado("User is inactive or removed")
    return user


async def get_current_user_id(
    credentials: HTTPAuthorizationCredentials = Depends(security),
    db: AsyncSession = Depends(get_db)
) -> uuid.UUID:
    user = await _usuario_do_token(credentials.credentials, db)

    if settings.REQUIRE_EMAIL_VERIFICATION and not user.is_verified:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Account not verified. Please confirm your email.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return user.id


security_optional = HTTPBearer(auto_error=False)

async def get_optional_user_id(
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security_optional),
    db: AsyncSession = Depends(get_db)
) -> Optional[uuid.UUID]:
    """Retorna o ID do usuario autenticado, ou None para visitante

    Sem credencial ou com conta nao verificada (quando exigida) segue como visitante.
    Credencial invalida, revogada ou expirada recebe 401
    """
    if not credentials:
        return None
    user = await _usuario_do_token(credentials.credentials, db)
    if settings.REQUIRE_EMAIL_VERIFICATION and not user.is_verified:
        return None
    return user.id
