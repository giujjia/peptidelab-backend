from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    PROJECT_NAME: str = "PeptideLab"
    API_V1_STR: str = "/api/v1"

    DATABASE_URL: str
    DB_ECHO: bool = False
    JWT_SECRET: str

    FRONTEND_URL: str = "http://localhost:5173"
    ENABLE_DOCS: bool = True
    ENVIRONMENT: str = "development"

    USER_STORAGE_QUOTA: int = 200 * 1024 * 1024
    REQUIRE_EMAIL_VERIFICATION: bool = False

    # Resend & Email Limits Configuration
    RESEND_API_KEY: str = ""
    EMAILS_FROM: str = "noreply@peptidelab.com"
    EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS: int = 24
    EMAIL_RESEND_COOLDOWN_SECONDS: int = 60
    EMAIL_RESEND_MAX_PER_DAY: int = 5
    RESEND_MONTHLY_LIMIT: int = 3000
    RESEND_ALERT_THRESHOLD_PERCENT: int = 80
    RESEND_HARD_BLOCK_THRESHOLD_PERCENT: int = 95

    # SMTP Configuration (Fallback)
    SMTP_HOST: str = ""
    SMTP_PORT: int = 587
    SMTP_USER: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True

settings = Settings()

