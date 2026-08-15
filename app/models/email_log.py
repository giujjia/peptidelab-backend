import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, DateTime
from sqlalchemy.dialects.postgresql import UUID
from app.core.database import Base

class EmailLog(Base):
    __tablename__ = "email_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    masked_email = Column(String, nullable=False)
    recipient_hash = Column(String, index=True, nullable=False)
    reason = Column(String, nullable=False)
    status = Column(String, nullable=False)
    provider = Column(String, default="resend", nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), index=True, nullable=False)
