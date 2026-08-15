from pydantic import BaseModel, ConfigDict
from typing import Optional
from datetime import datetime
from uuid import UUID
from enum import Enum
from app.models.job import JobStatus

class MutationType(str, Enum):
    missense = "missense"
    indel = "indel"
    frameshift = "frameshift"
    stoploss = "stoploss"

class JobCreate(BaseModel):
    mutation_type: MutationType
    input_mode: str
    input_text: Optional[str] = None
    file_url: Optional[str] = None

class JobResponse(BaseModel):
    id: UUID
    user_id: UUID
    mutation_type: MutationType
    input_mode: str
    input_text: Optional[str]
    file_url: Optional[str]
    
    output_fasta_path: Optional[str]
    output_dbf_path: Optional[str]
    output_dbpepmutref_path: Optional[str]
    output_inframe_path: Optional[str]
    output_ext_path: Optional[str]
    error_message: Optional[str]

    status: JobStatus
    size_bytes: Optional[int] = 0
    created_at: datetime
    updated_at: datetime

    model_config = ConfigDict(from_attributes=True)
