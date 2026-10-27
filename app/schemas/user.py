import re
from pydantic import BaseModel, ConfigDict, field_validator
from uuid import UUID
from datetime import datetime
from typing import Optional

# Mesma regra do frontend (src/services/accountRules.ts): espacos nas pontas sao removidos,
# o restante nao pode ter espaco nem quebra de linha
RE_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
EMAIL_MAX_LENGTH = 254
PASSWORD_MIN_LENGTH = 6


def normalizar_email(v) -> Optional[str]:
    """E-mail aparado e em minusculas, ou None se o formato for invalido"""
    if not isinstance(v, str):
        return None
    email = v.strip().lower()
    if len(email) > EMAIL_MAX_LENGTH or not RE_EMAIL.fullmatch(email):
        return None
    return email


def validar_email_format(v: str) -> str:
    email = normalizar_email(v)
    if email is None:
        raise ValueError("Formato de e-mail inválido")
    return email

def validar_senha_forte(v: str) -> str:
    # len conta pontos de codigo Unicode, como [...senha].length no frontend
    if len(v) < PASSWORD_MIN_LENGTH:
        raise ValueError("A senha deve ter pelo menos 6 caracteres")
    return v

class UserRegister(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def validar_email(cls, v: str) -> str:
        return validar_email_format(v)

    @field_validator("password")
    @classmethod
    def validar_senha(cls, v: str) -> str:
        return validar_senha_forte(v)

class UserLogin(BaseModel):
    email: str
    password: str

    @field_validator("email")
    @classmethod
    def validar_email(cls, v: str) -> str:
        return validar_email_format(v)

class TokenResponse(BaseModel):
    access_token: str
    token_type: str

class UserResponse(BaseModel):
    id: UUID
    email: str
    role: str
    active_status: bool
    is_verified: bool = False
    created_at: datetime
    deleted_at: Optional[datetime] = None

    model_config = ConfigDict(from_attributes=True)

class ForgotPasswordRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def validar_email(cls, v: str) -> str:
        return validar_email_format(v)

class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str

    @field_validator("new_password")
    @classmethod
    def validar_senha(cls, v: str) -> str:
        return validar_senha_forte(v)

class ResendVerificationRequest(BaseModel):
    email: str

    @field_validator("email")
    @classmethod
    def validar_email(cls, v: str) -> str:
        return validar_email_format(v)

class VerifyEmailRequest(BaseModel):
    token: str

class UserRegisterResponse(UserResponse):
    access_token: str
    token_type: str = "bearer"

