from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, HttpUrl

from app.models import AnalysisType, JobStatus


class JobCreateRequest(BaseModel):
    document_url: HttpUrl
    analysis_type: AnalysisType


class JobCreatedMinimal(BaseModel):
    """POST /jobs returns only this body (202). Use Location header and on-disk progress file for the rest."""

    job_id: UUID


class JobResponse(BaseModel):
    id: UUID
    document_url: str
    analysis_type: AnalysisType
    status: JobStatus
    correlation_id: str
    result_json: dict | None = None
    error_code: str | None = None
    error_message: str | None = None
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None
    token_total: int = 0

    class Config:
        from_attributes = True


class JobListResponse(BaseModel):
    jobs: list[JobResponse]
    total: int


class HealthResponse(BaseModel):
    status: str
    checks: dict[str, str]


class ErrorResponse(BaseModel):
    detail: str = Field(..., description="Human-readable error detail")
