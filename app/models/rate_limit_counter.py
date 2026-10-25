from sqlalchemy import Column, String, Integer, Float
from app.core.database import Base


class RateLimitCounter(Base):
    """Contador de requisicoes por chave, compartilhado entre todos os processos da API"""
    __tablename__ = "rate_limit_counters"

    key = Column(String, primary_key=True)
    count = Column(Integer, nullable=False, default=1)
    # Epoch em segundos, evita diferenca de timezone entre bancos
    reset_at = Column(Float, nullable=False, index=True)
