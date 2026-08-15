from datetime import datetime, timezone
from sqlalchemy import Column, String, DateTime, Integer
from app.core.database import Base

class EmailRateLimit(Base):
    __tablename__ = "email_rate_limits"

    key = Column(String, primary_key=True, index=True)
    last_sent_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False)
    count = Column(Integer, default=1, nullable=False)
    expires_at = Column(DateTime(timezone=True), nullable=False)
