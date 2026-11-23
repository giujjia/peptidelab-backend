from pydantic import model_validator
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
    # Aplica alembic upgrade head no startup, depois do create_all
    RUN_MIGRATIONS_ON_STARTUP: bool = True

    USER_STORAGE_QUOTA: int = 200 * 1024 * 1024
    STORAGE_DIR: str = ""
    REQUIRE_EMAIL_VERIFICATION: bool = False

    # Origens cujo X-Real-IP e aceito (IPs ou redes CIDR separados por virgula)
    TRUSTED_PROXIES: str = "127.0.0.0/8,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,::1/128"

    # Limites de custo da Analysis Tool
    ANALYSIS_MAX_FILES: int = 10
    ANALYSIS_MAX_XLSX_UNCOMPRESSED: int = 100 * 1024 * 1024
    ANALYSIS_MAX_ROWS: int = 500_000
    ANALYSIS_MAX_CELLS: int = 10_000_000
    TASKS_MAX_ACTIVE_USER: int = 3
    TASKS_MAX_ACTIVE_GUEST_SESSION: int = 1
    TASKS_MAX_ACTIVE_GUEST_GLOBAL: int = 20
    TASKS_MAX_ACTIVE_GLOBAL: int = 200
    ESM_MAX_ROWS_USER: int = 200
    ESM_MAX_ACTIVE_USER: int = 1
    ESM_MAX_ACTIVE_GLOBAL: int = 3

    # Cota do Processor: Jobs ativos reservam saida estimada como multiplo da entrada
    JOBS_MAX_ACTIVE_USER: int = 3
    JOBS_MAX_SAVED_USER: int = 50
    JOB_OUTPUT_RESERVE_FACTOR: int = 3
    JOB_RETENTION_DAYS: int = 14
    DISK_BLOCK_THRESHOLD_PERCENT: float = 95.0

    # Resend & Email Limits Configuration
    RESEND_API_KEY: str = ""
    EMAILS_FROM: str = "PeptideLab <noreply@peptidelab.win>"
    EMAIL_VERIFICATION_TOKEN_EXPIRY_HOURS: int = 24
    EMAIL_RESEND_COOLDOWN_SECONDS: int = 60
    EMAIL_RESEND_MAX_PER_DAY: int = 5
    RESEND_MONTHLY_LIMIT: int = 3000
    RESEND_ALERT_THRESHOLD_PERCENT: int = 80
    RESEND_HARD_BLOCK_THRESHOLD_PERCENT: int = 95

    @model_validator(mode="after")
    def _validate_production_secrets(self):
        if self.ENVIRONMENT.lower() == "production":
            if len(self.JWT_SECRET) < 32 or "peptidelabdevelopment" in self.JWT_SECRET.lower():
                raise ValueError("JWT_SECRET must be a strong 32+ char secret in production")
        return self


settings = Settings()

