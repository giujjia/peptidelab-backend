import re
from pydantic import BaseModel, ConfigDict, field_validator
from uuid import UUID
from datetime import datetime
from typing import Optional

RE_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

def validar_email_format(v: str) -> str:
    if not RE_EMAIL.match(v):
        raise ValueError("Formato de e-mail inválido")
    return v.lower().strip()

def validar_senha_forte(v: str) -> str:
    if len(v) < 6:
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

