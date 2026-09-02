import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, DateTime, Enum, Text, Integer, ForeignKey
from sqlalchemy.dialects.postgresql import UUID
import enum
from app.core.database import Base

class JobStatus(str, enum.Enum):
    PENDING = "PENDING"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"

class Job(Base):
    __tablename__ = "jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), index=True, nullable=False)
    mutation_type = Column(String, nullable=False)
    input_mode = Column(String, nullable=False)
    input_text = Column(String, nullable=True)
    file_url = Column(String, nullable=True)
    
    output_fasta_path = Column(String, nullable=True)
    output_dbf_path = Column(String, nullable=True)
    output_dbpepmutref_path = Column(String, nullable=True)
    output_inframe_path = Column(String, nullable=True)
    output_ext_path = Column(String, nullable=True)
    error_message = Column(String, nullable=True)
    
    status = Column(Enum(JobStatus), default=JobStatus.PENDING, nullable=False)
    created_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc))
    updated_at = Column(DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), onupdate=lambda: datetime.now(timezone.utc))
    
    started_at = Column(DateTime(timezone=True), nullable=True)
    finished_at = Column(DateTime(timezone=True), nullable=True)
    heartbeat_at = Column(DateTime(timezone=True), nullable=True)
    attempts = Column(Integer, default=0, nullable=False)
    max_attempts = Column(Integer, default=3, nullable=False)
